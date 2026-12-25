"""QR pairing over MCP: one in-flight Telethon QR login per hosted session.

``pairing_start`` opens a fresh Telethon client on a temporary session file
and asks Telegram for a login token. A background task waits for the scan,
rotating the code whenever Telegram expires it, until the pairing window
(``PAIRING_TTL``) closes. On a scan the temporary file becomes the session's
stored file (see ``Runtime.persist_pairing``). ``pairing_complete`` reads that
state, optionally blocking until it changes.

Statuses: ``awaiting_scan`` (with ``code``, the ``tg://login`` URL to show as
a QR code), ``success``, ``password_required`` (two-step verification is on
and no password was supplied), ``password_invalid`` (the supplied one was
wrong), ``timeout``, ``error``; and ``not_pairing`` when nothing is in flight.

Two-step verification: the caller sends the account's password in the
``X-Telegram-Password`` header on the pairing calls (the gateway middleware
hands it to :meth:`PairingManager.offer_password`). It is kept in memory for
at most one pairing window, used once if Telegram asks for it after the scan
(Telethon turns it into an SRP proof; the password itself never goes to
Telegram), and dropped when the pairing ends. It is never stored or logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError
from telethon.tl.functions.account import GetPasswordRequest

logger = logging.getLogger(__name__)

AWAITING_SCAN = "awaiting_scan"
SUCCESS = "success"
PASSWORD_REQUIRED = "password_required"
PASSWORD_INVALID = "password_invalid"
TIMEOUT = "timeout"
ERROR = "error"
NOT_PAIRING = "not_pairing"

TERMINAL = frozenset({SUCCESS, PASSWORD_REQUIRED, PASSWORD_INVALID, TIMEOUT, ERROR})

SCAN_HELP = (
    "Show `code` as a QR code. On the phone: Telegram > Settings > Devices > "
    "Link Desktop Device, then scan it. Call pairing_complete to wait for the "
    "scan; it returns a new code whenever Telegram rotates it."
)

PASSWORD_HELP = (
    "This Telegram account has two-step verification enabled and no password "
    "was supplied, so nothing was stored. Send the account's two-step "
    "verification password in the X-Telegram-Password header (in Overslash: "
    "set the service's Telegram 2FA password) and call pairing_start again."
)

PASSWORD_INVALID_HELP = (
    "Telegram rejected the two-step verification password, so nothing was "
    "stored. Correct the password (in Overslash: the service's Telegram 2FA "
    "password) and call pairing_start again."
)

ClientFactory = Callable[[Path], Any]
SuccessHandler = Callable[[str, Any, Any, Path], Awaitable[None]]


@dataclass
class Pairing:
    sid: str
    client: Any
    temp_path: Path
    deadline: float
    status: str = AWAITING_SCAN
    code: str = ""
    code_expires_at: float = 0.0
    hint: str = ""
    error: str = ""
    user: dict[str, Any] = field(default_factory=dict)
    version: int = 0
    finished_at: float | None = None
    task: asyncio.Task[None] | None = None
    changed: asyncio.Condition = field(default_factory=asyncio.Condition)

    async def update(self, **values: Any) -> None:
        async with self.changed:
            for k, v in values.items():
                setattr(self, k, v)
            if values.get("status") in TERMINAL:
                self.finished_at = time.time()
            self.version += 1
            self.changed.notify_all()

    def snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status}
        if self.status == AWAITING_SCAN:
            out["code"] = self.code
            out["timeout_ms"] = max(0, int((self.code_expires_at - time.time()) * 1000))
            out["pairing_expires_in_s"] = max(0, int(self.deadline - time.time()))
            out["instructions"] = SCAN_HELP
        elif self.status == SUCCESS:
            out.update(self.user)
        elif self.status in (PASSWORD_REQUIRED, PASSWORD_INVALID):
            if self.hint:
                out["hint"] = self.hint
            out["message"] = (
                PASSWORD_HELP
                if self.status == PASSWORD_REQUIRED
                else PASSWORD_INVALID_HELP
            )
        elif self.status == TIMEOUT:
            out["message"] = (
                "No scan before the pairing window closed. Call pairing_start again."
            )
        elif self.status == ERROR:
            out["error"] = self.error
        return out


def _expires_epoch(qr: Any) -> float:
    expires = getattr(qr, "expires", None)
    if isinstance(expires, dt.datetime):
        return expires.timestamp()
    return time.time() + 30


def _user_summary(user: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"user_id": getattr(user, "id", None)}
    if username := getattr(user, "username", None):
        out["username"] = username
    name = " ".join(
        p
        for p in (getattr(user, "first_name", None), getattr(user, "last_name", None))
        if p
    )
    if name:
        out["name"] = name
    return out


class PairingManager:
    def __init__(
        self,
        *,
        session_dir: Path,
        pairing_ttl: float,
        client_factory: ClientFactory,
        on_success: SuccessHandler,
    ) -> None:
        self._dir = session_dir
        self._ttl = pairing_ttl
        self._factory = client_factory
        self._on_success = on_success
        self._pairings: dict[str, Pairing] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # sid -> (two-step verification password, monotonic expiry).
        self._passwords: dict[str, tuple[str, float]] = {}

    def offer_password(self, sid: str, password: str) -> None:
        """Hold ``password`` for ``sid``'s next scan, for one pairing window."""
        self._passwords[sid] = (password, time.monotonic() + self._ttl)

    def has_password(self, sid: str) -> bool:
        entry = self._passwords.get(sid)
        return entry is not None and entry[1] > time.monotonic()

    def _take_password(self, sid: str) -> str | None:
        entry = self._passwords.pop(sid, None)
        if entry is None or entry[1] <= time.monotonic():
            return None
        return entry[0]

    def forget_password(self, sid: str) -> None:
        self._passwords.pop(sid, None)

    def temp_path(self, sid: str) -> Path:
        """A fresh file per attempt, so an old attempt can never touch a new one's."""
        return self._dir / f"pairing-{sid}-{uuid.uuid4().hex[:12]}.session"

    def get(self, sid: str) -> Pairing | None:
        return self._pairings.get(sid)

    async def start(self, sid: str) -> Pairing:
        lock = self._locks.setdefault(sid, asyncio.Lock())
        async with lock:
            return await self._start(sid)

    async def _start(self, sid: str) -> Pairing:
        await self.cancel(sid)
        temp = self.temp_path(sid)
        client = self._factory(temp)
        try:
            await client.connect()
            qr = await client.qr_login()
        except Exception:
            await _disconnect(client)
            _unlink(temp)
            raise
        pairing = Pairing(
            sid=sid,
            client=client,
            temp_path=temp,
            deadline=time.time() + self._ttl,
            code=qr.url,
            code_expires_at=_expires_epoch(qr),
        )
        self._pairings[sid] = pairing
        pairing.task = asyncio.create_task(self._run(pairing, qr))
        return pairing

    async def wait(self, sid: str, timeout: float) -> Pairing | None:
        """Block until the pairing changes or reaches a terminal state."""
        pairing = self._pairings.get(sid)
        if pairing is None or pairing.status in TERMINAL or timeout <= 0:
            return pairing
        seen = pairing.version
        async with pairing.changed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    pairing.changed.wait_for(lambda: pairing.version != seen),
                    timeout,
                )
        return pairing

    async def cancel(self, sid: str) -> None:
        pairing = self._pairings.pop(sid, None)
        if pairing is None:
            return
        # A password offered with this call (pairing_start replacing an old
        # attempt) is kept: it belongs to the new attempt, not this one.
        if pairing.task is not None and not pairing.task.done():
            pairing.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pairing.task
        await _disconnect(pairing.client)
        _unlink(pairing.temp_path)

    async def cancel_all(self) -> None:
        for sid in list(self._pairings):
            await self.cancel(sid)
        self._passwords.clear()

    async def sweep(self) -> None:
        """Drop finished pairings once their window has passed."""
        now = time.time()
        for sid, p in list(self._pairings.items()):
            if p.finished_at is not None and now > max(p.deadline, p.finished_at + 60):
                await self.cancel(sid)
        mono = time.monotonic()
        for sid, (_, expires) in list(self._passwords.items()):
            if expires <= mono:
                del self._passwords[sid]
        for sid, lock in list(self._locks.items()):
            if sid not in self._pairings and not lock.locked():
                del self._locks[sid]

    async def _run(self, pairing: Pairing, qr: Any) -> None:
        client = pairing.client
        keep_file = False
        try:
            while True:
                left = pairing.deadline - time.time()
                if left <= 0:
                    await pairing.update(status=TIMEOUT)
                    return
                code_left = max(1.0, pairing.code_expires_at - time.time())
                try:
                    user = await qr.wait(timeout=min(code_left, left))
                except TimeoutError:
                    if time.time() >= pairing.deadline:
                        await pairing.update(status=TIMEOUT)
                        return
                    await qr.recreate()
                    await pairing.update(
                        code=qr.url, code_expires_at=_expires_epoch(qr)
                    )
                    continue
                except SessionPasswordNeededError:
                    password = self._take_password(pairing.sid)
                    if password is None:
                        hint = ""
                        with contextlib.suppress(Exception):
                            hint = (
                                (await client(GetPasswordRequest())).hint or ""
                            ).strip()
                        await pairing.update(status=PASSWORD_REQUIRED, hint=hint)
                        return
                    try:
                        user = await client.sign_in(password=password)
                    except PasswordHashInvalidError:
                        hint = ""
                        with contextlib.suppress(Exception):
                            hint = (
                                (await client(GetPasswordRequest())).hint or ""
                            ).strip()
                        await pairing.update(status=PASSWORD_INVALID, hint=hint)
                        return
                    finally:
                        del password
                await _disconnect(client)
                try:
                    await self._on_success(pairing.sid, client, user, pairing.temp_path)
                except Exception as e:
                    logger.error(
                        "Storing paired session %s... failed: %s",
                        pairing.sid[:8],
                        type(e).__name__,
                    )
                    await pairing.update(
                        status=ERROR,
                        error="The scan worked but storing the session failed; pair again.",
                    )
                    return
                keep_file = True
                await pairing.update(status=SUCCESS, user=_user_summary(user))
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "Pairing %s... failed: %s", pairing.sid[:8], type(e).__name__
            )
            await pairing.update(
                status=ERROR, error=f"Telegram refused the login ({type(e).__name__})."
            )
        finally:
            if self._pairings.get(pairing.sid) is pairing:
                self.forget_password(pairing.sid)
            await _disconnect(client)
            if not keep_file:
                _unlink(pairing.temp_path)


async def _disconnect(client: Any) -> None:
    with contextlib.suppress(Exception):
        if client.is_connected():
            await client.disconnect()


def _unlink(path: Path) -> None:
    for suffix in ("", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
