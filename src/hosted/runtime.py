"""Hosted-mode lifecycle: owner lock, session registry, pairing and cleanup.

One ``Runtime`` per process. ``start()`` runs in the server lifespan; it takes
the store's owner lock (waiting up to ``LOCK_WAIT`` in the background, so
``/health`` answers meanwhile and a rolling deploy can hand over), loads the
registry, and starts the idle sweep. Until the lock is held the gateway
answers ``503 starting`` to everything but ``/health``: no Telegram client is
ever opened by a process that does not own the store.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

from src.hosted.pairing import PairingManager
from src.hosted.registry import Registry
from src.hosted.settings import HostedConfigError, HostedSettings
from src.hosted.store import LockHeldError, SessionStore

logger = logging.getLogger(__name__)

STARTING = "starting"
READY = "ready"
STOPPED = "stopped"
LOST = "lock_lost"

LOCK_RETRY_SECONDS = 1.0


def _default_client_factory(path: Path) -> Any:
    from src.server_components.web_setup import create_session_client

    return create_session_client(path)


def _request_shutdown() -> None:
    """Ask uvicorn to stop the way a deploy would (SIGTERM)."""
    os.kill(os.getpid(), signal.SIGTERM)


def _exit_now() -> None:
    """Exit without running shutdown: nothing may be written back any more."""
    logging.shutdown()
    os._exit(70)


class Runtime:
    def __init__(
        self,
        settings: HostedSettings,
        store: SessionStore,
        *,
        session_dir: Path,
        s3: bool,
        client_factory: Any = None,
        on_fatal: Any = _request_shutdown,
        on_lock_lost: Any = _exit_now,
    ) -> None:
        self.settings = settings
        self.store = store
        self.s3 = s3
        self.state = STARTING
        self.registry = Registry(
            store,
            max_sessions=settings.max_sessions,
            touch_interval=settings.touch_interval_seconds,
        )
        self.pairing = PairingManager(
            session_dir=session_dir,
            pairing_ttl=settings.pairing_ttl_seconds,
            client_factory=client_factory or _default_client_factory,
            on_success=self.persist_pairing,
        )
        self._session_dir = session_dir
        self._on_fatal = on_fatal
        self._on_lock_lost = on_lock_lost
        self._lock_held = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._ready = asyncio.Event()

    @property
    def ready(self) -> bool:
        return self.state == READY

    async def wait_ready(self, timeout: float) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout)
        return self.ready

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        # Telethon keeps its working copy here whatever the store, and SQLite
        # does not create missing directories.
        self._session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        await self.store.open()
        if self.settings.lock_wait_seconds <= 0:
            try:
                await self.store.lock.try_acquire()
            except LockHeldError:
                raise HostedConfigError(
                    "Another process holds this session store. Stop it, or set "
                    "LOCK_WAIT so this one waits for it to exit."
                ) from None
            self._lock_held = True
            await self._become_ready()
        else:
            self._tasks.append(asyncio.create_task(self._acquire_with_wait()))

    async def _acquire_with_wait(self) -> None:
        deadline = time.monotonic() + self.settings.lock_wait_seconds
        logged = False
        while True:
            try:
                await self.store.lock.try_acquire()
            except Exception as e:
                if time.monotonic() >= deadline:
                    logger.critical(
                        "No session store lock after LOCK_WAIT=%ss; exiting",
                        self.settings.lock_wait_seconds,
                    )
                    self._on_fatal()
                    return
                if not isinstance(e, LockHeldError):
                    logger.error(
                        "Taking the session store lock failed: %s", type(e).__name__
                    )
                elif not logged:
                    logger.info("Session store is locked by another process; waiting")
                    logged = True
                await asyncio.sleep(LOCK_RETRY_SECONDS)
                continue
            self._lock_held = True
            await self._become_ready()
            return

    async def _become_ready(self) -> None:
        _remove_orphan_pairing_files(self._session_dir)
        await self.registry.load()
        if (interval := self.store.lock.renew_interval) is not None:
            self._tasks.append(asyncio.create_task(self._renew_loop(interval)))
        self._tasks.append(asyncio.create_task(self._sweep_loop()))
        self.state = READY
        self._ready.set()
        logger.info("Hosted mode ready: %d stored session(s)", len(self.registry))

    async def _renew_loop(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            if not await self.store.lock.renew():
                await self._lock_lost()
                return

    async def _lock_lost(self) -> None:
        """Another process may own the store now: drop every connection and exit.

        The process exits at once rather than shutting down gracefully: a
        graceful shutdown writes sessions back, and in-flight requests could
        reconnect clients meanwhile. The new owner's copy wins.
        """
        logger.critical(
            "Session store lock lost; disconnecting all sessions and exiting"
        )
        self.state = LOST
        self._lock_held = False
        from src.client import connection

        entries = list(connection._session_cache.values())
        connection._session_cache.clear()
        for client, _ in entries:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), 2)
        for pairing in list(self.pairing._pairings.values()):
            if pairing.task is not None:
                pairing.task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pairing.client.disconnect(), 2)
        self._on_lock_lost()

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.sweep_interval_seconds)
            try:
                await self.sweep()
            except Exception as e:
                logger.error("Hosted idle sweep failed: %s", type(e).__name__)

    async def sweep(self) -> int:
        """Delete sessions idle past SESSION_IDLE_TTL; returns how many."""
        await self.pairing.sweep()
        removed = 0
        for sid in self.registry.idle(self.settings.session_idle_ttl_seconds):
            if self.pairing.get(sid) is not None:
                continue
            try:
                await self.close_session(sid)
            except Exception as e:
                logger.error(
                    "Removing idle session %s... failed: %s", sid[:8], type(e).__name__
                )
                continue
            removed += 1
        if removed:
            logger.info("Idle sweep removed %d session(s)", removed)
        return removed

    async def stop(self) -> None:
        """Release everything. Call after upstream has evicted its clients."""
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        await self.pairing.cancel_all()
        if self._lock_held:
            await self.store.lock.release()
            self._lock_held = False
        self.state = STOPPED

    # ------------------------------------------------------------------
    # session operations
    # ------------------------------------------------------------------

    async def persist_pairing(
        self, sid: str, client: Any, user: Any, temp: Path
    ) -> None:
        """Turn a scanned pairing's temporary file into the session's stored file."""
        if self.state != READY:
            raise RuntimeError("not the store owner any more")
        final = self.store.local_session_path(sid)
        os.replace(temp, final)
        if self.s3:
            from src import s3_session

            try:
                stored = await s3_session.checkpoint_and_upload(sid, final)
            except Exception:
                stored = False
            if not stored:
                final.unlink(missing_ok=True)
                raise RuntimeError("upload of the paired session failed")
        await self.registry.mark_paired(sid)
        logger.info("Session %s... paired", sid[:8])

    async def close_session(self, sid: str) -> bool:
        """Log out of Telegram (best effort) and delete everything stored.

        Returns whether Telegram confirmed the log-out.
        """
        await self.pairing.cancel(sid)
        self.pairing.forget_password(sid)
        remote_logout = False
        # Also when the record says unpaired but data exists (e.g. the record
        # write failed after a scan): a stored session is a live device.
        if self.registry.is_paired(sid) or await _has_data(self.store, sid):
            remote_logout = await _log_out(sid)
        await _drop_cached_client(sid)
        try:
            await self.store.delete_session_data(sid)
        finally:
            await self.registry.forget(sid)
        logger.info("Session %s... closed (remote_logout=%s)", sid[:8], remote_logout)
        return remote_logout


async def _has_data(store: SessionStore, sid: str) -> bool:
    try:
        return await store.has_session_data(sid)
    except Exception:
        return False


async def _log_out(sid: str) -> bool:
    from src.client import connection

    try:
        client = await connection._get_client_by_token(sid)
        if not client.is_connected():
            await client.connect()
        return bool(await client.log_out())
    except Exception as e:
        logger.warning("Log-out of session %s... failed: %s", sid[:8], type(e).__name__)
        return False


async def _drop_cached_client(sid: str) -> None:
    """Remove *sid* from upstream's client cache without writing it back."""
    from src.client import connection

    async with connection._cache_lock:
        cached = connection._session_cache.pop(sid, None)
        connection._creation_locks.pop(sid, None)
    async with connection._failure_lock:
        connection._connection_failures.pop(sid, None)
    if cached is not None:
        with contextlib.suppress(Exception):
            await cached[0].disconnect()


def _remove_orphan_pairing_files(session_dir: Path) -> None:
    for path in session_dir.glob("pairing-*.session*"):
        path.unlink(missing_ok=True)
