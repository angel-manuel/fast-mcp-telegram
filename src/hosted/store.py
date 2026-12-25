"""Where hosted-mode state lives: session records, session data and the owner lock.

Two backends, picked by upstream's ``S3_SESSION_STORAGE`` switch:

* ``LocalStore`` — ``SESSION_DIR`` on a local disk. Records are
  ``hosted/<id>.json``; Telethon's own file stays ``<id>.session`` (upstream's
  layout). The owner lock is ``flock`` on ``hosted/owner.lock``, which only
  excludes processes on the same host.
* ``S3Store`` — any S3-compatible bucket (``AWS_S3_BUCKET``, endpoint from
  ``AWS_ENDPOINT_URL``). Records are ``hosted/<id>.json`` objects; Telethon's
  file is upstream's ``<id>.session`` object. The owner lock is a lease object
  written with conditional requests (``If-None-Match`` / ``If-Match``), so the
  backend must honour them; ``open()`` checks that it does.

A record holds only timestamps. Nothing here ever sees a raw token.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from src.hosted.settings import HostedConfigError
from src.hosted.tokens import SESSION_ID_RE

logger = logging.getLogger(__name__)

RECORD_PREFIX = "hosted/"
LOCK_KEY = "hosted/owner.lock"


@dataclass
class SessionRecord:
    """Lifecycle timestamps of one hosted session (epoch seconds)."""

    created_at: float
    last_used_at: float
    paired_at: float | None = None

    @property
    def paired(self) -> bool:
        return self.paired_at is not None

    def to_bytes(self) -> bytes:
        return json.dumps({"v": 1, **asdict(self)}, sort_keys=True).encode()

    @classmethod
    def from_bytes(cls, data: bytes) -> SessionRecord:
        raw = json.loads(data)
        return cls(
            created_at=float(raw["created_at"]),
            last_used_at=float(raw["last_used_at"]),
            paired_at=None if raw.get("paired_at") is None else float(raw["paired_at"]),
        )


class LockHeldError(Exception):
    """Another process owns the store."""


class OwnerLock(Protocol):
    async def try_acquire(self) -> None:
        """Take the lock or raise ``LockHeldError``."""

    async def renew(self) -> bool:
        """Extend the lock; False means it was lost."""

    async def release(self) -> None: ...

    @property
    def renew_interval(self) -> float | None:
        """Seconds between renewals, or None when the lock needs none."""


class SessionStore(Protocol):
    lock: OwnerLock

    async def open(self) -> None: ...

    async def list_records(self) -> dict[str, SessionRecord]: ...

    async def put_record(self, sid: str, record: SessionRecord) -> None: ...

    async def delete_record(self, sid: str) -> None: ...

    async def delete_session_data(self, sid: str) -> None: ...

    async def has_session_data(self, sid: str) -> bool: ...

    def local_session_path(self, sid: str) -> Path: ...


def _check_sid(sid: str) -> str:
    if not SESSION_ID_RE.fullmatch(sid):
        raise ValueError("invalid session id")
    return sid


def _unlink_session_files(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Local disk
# --------------------------------------------------------------------------


class FileLock:
    """``flock`` on a file: excludes other processes on the same host."""

    renew_interval = None

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    async def try_acquire(self) -> None:
        import fcntl

        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise LockHeldError(str(self._path)) from None
        self._fd = fd

    async def renew(self) -> bool:
        return self._fd is not None

    async def release(self) -> None:
        if self._fd is None:
            return
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None


class LocalStore:
    def __init__(self, session_dir: Path) -> None:
        self._dir = session_dir
        self._records = session_dir / "hosted"
        self.lock: OwnerLock = FileLock(self._records / "owner.lock")

    async def open(self) -> None:
        self._records.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self._records, 0o700)

    def _record_path(self, sid: str) -> Path:
        return self._records / f"{_check_sid(sid)}.json"

    def local_session_path(self, sid: str) -> Path:
        return self._dir / f"{_check_sid(sid)}.session"

    async def list_records(self) -> dict[str, SessionRecord]:
        def _scan() -> dict[str, SessionRecord]:
            out: dict[str, SessionRecord] = {}
            for p in self._records.glob("*.json"):
                if not SESSION_ID_RE.fullmatch(p.stem):
                    continue
                try:
                    out[p.stem] = SessionRecord.from_bytes(p.read_bytes())
                except (OSError, ValueError, KeyError) as e:
                    logger.warning(
                        "Skipping unreadable session record %s: %s", p.stem[:8], e
                    )
            return out

        return await asyncio.to_thread(_scan)

    async def put_record(self, sid: str, record: SessionRecord) -> None:
        path = self._record_path(sid)

        def _write() -> None:
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(record.to_bytes())
            os.replace(tmp, path)

        await asyncio.to_thread(_write)

    async def delete_record(self, sid: str) -> None:
        self._record_path(sid).unlink(missing_ok=True)

    async def delete_session_data(self, sid: str) -> None:
        _unlink_session_files(self.local_session_path(sid))

    async def has_session_data(self, sid: str) -> bool:
        return self.local_session_path(sid).is_file()


# --------------------------------------------------------------------------
# S3-compatible object storage
# --------------------------------------------------------------------------


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    return str(response.get("Error", {}).get("Code", ""))


def _is_precondition_failure(exc: Exception) -> bool:
    return _error_code(exc) in {
        "PreconditionFailed",
        "412",
        "ConditionalRequestConflict",
        "409",
    }


def _is_not_found(exc: Exception) -> bool:
    return _error_code(exc) in {"NoSuchKey", "404", "NotFound"}


class S3Lease:
    """Owner lease kept in one object, taken and renewed with conditional writes.

    Safety rests on two margins. The holder treats the lease as lost once
    ``ttl - margin`` has passed since its last confirmed write, whatever the
    reason it could not renew (``valid_until``, monotonic). A contender takes
    an expired lease over only ``margin`` after the expiry the holder wrote,
    to absorb clock skew between hosts. Every S3 call made for the lease is
    bounded by ``ttl / 6``.
    """

    def __init__(self, store: S3Store, ttl: float) -> None:
        self._store = store
        self._ttl = ttl
        self._margin = ttl / 6
        self._owner = uuid.uuid4().hex
        self._etag: str | None = None
        self._valid_until = 0.0

    @property
    def renew_interval(self) -> float:
        return self._ttl / 3

    async def _put(self, **kwargs: Any) -> dict:
        client, bucket = await self._store.client()
        return await asyncio.wait_for(
            client.put_object(Bucket=bucket, Key=LOCK_KEY, **kwargs), self._margin
        )

    def _confirmed(self, started: float, resp: dict) -> None:
        self._etag = resp["ETag"]
        self._valid_until = started + self._ttl - self._margin

    def _body(self, expires_at: float) -> bytes:
        return json.dumps({"owner": self._owner, "expires_at": expires_at}).encode()

    async def try_acquire(self) -> None:
        started = time.monotonic()
        body = self._body(time.time() + self._ttl)
        try:
            resp = await self._put(Body=body, IfNoneMatch="*")
        except Exception as e:
            if not _is_precondition_failure(e):
                raise
        else:
            self._confirmed(started, resp)
            return

        # Someone wrote the lease before: take it over only once it expired.
        client, bucket = await self._store.client()
        try:
            resp = await asyncio.wait_for(
                client.get_object(Bucket=bucket, Key=LOCK_KEY), self._margin
            )
            async with resp["Body"] as stream:
                current = json.loads(await stream.read())
            etag = resp["ETag"]
        except Exception as e:
            if _is_not_found(e):
                raise LockHeldError("lease released concurrently; retry") from None
            raise
        expires_at = float(current.get("expires_at", 0))
        # expires_at == 0 is an explicit release: no skew to wait out.
        if expires_at > 0 and expires_at + self._margin > time.time():
            raise LockHeldError("lease held by another process")
        started = time.monotonic()
        try:
            resp = await self._put(Body=body, IfMatch=etag)
        except Exception as e:
            if _is_precondition_failure(e):
                raise LockHeldError("lease taken over concurrently") from None
            raise
        self._confirmed(started, resp)

    async def renew(self) -> bool:
        if self._etag is None:
            return False
        started = time.monotonic()
        try:
            resp = await self._put(
                Body=self._body(time.time() + self._ttl), IfMatch=self._etag
            )
        except Exception as e:
            if _is_precondition_failure(e) or _is_not_found(e):
                self._etag = None
                return False
            # Transient: still ours only while the last confirmed write holds.
            if time.monotonic() >= self._valid_until:
                logger.error("Lease renewal kept failing until it expired")
                self._etag = None
                return False
            logger.warning("Lease renewal failed (%s); retrying", type(e).__name__)
            return True
        self._confirmed(started, resp)
        return True

    async def release(self) -> None:
        """Expire the lease at once so the next owner need not wait for the TTL."""
        if self._etag is None:
            return
        with contextlib.suppress(Exception):
            await self._put(Body=self._body(0), IfMatch=self._etag)
        self._etag = None


class S3Store:
    def __init__(self, session_dir: Path, lease_ttl: float) -> None:
        self._dir = session_dir
        self.lock: OwnerLock = S3Lease(self, lease_ttl)

    async def client(self) -> tuple[Any, str]:
        from src import s3_session

        return await s3_session._get_client(), s3_session._manager._bucket

    async def open(self) -> None:
        """Refuse a backend that ignores conditional writes: the lease needs them."""
        client, bucket = await self.client()
        probe = f"{RECORD_PREFIX}.conditional-write-probe-{uuid.uuid4().hex}"
        await client.put_object(Bucket=bucket, Key=probe, Body=b"1", IfNoneMatch="*")
        try:
            await client.put_object(
                Bucket=bucket, Key=probe, Body=b"2", IfNoneMatch="*"
            )
        except Exception as e:
            if not _is_precondition_failure(e):
                raise
        else:
            raise HostedConfigError(
                "The S3 backend ignored If-None-Match, so it cannot hold the "
                "session lease. Use a backend with conditional writes (AWS S3, "
                "MinIO, Cloudflare R2) or local disk storage."
            )
        finally:
            with contextlib.suppress(Exception):
                await client.delete_object(Bucket=bucket, Key=probe)

    def _record_key(self, sid: str) -> str:
        return f"{RECORD_PREFIX}{_check_sid(sid)}.json"

    def local_session_path(self, sid: str) -> Path:
        return self._dir / f"{_check_sid(sid)}.session"

    async def list_records(self) -> dict[str, SessionRecord]:
        client, bucket = await self.client()
        out: dict[str, SessionRecord] = {}
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": RECORD_PREFIX}
            if token:
                kwargs["ContinuationToken"] = token
            page = await client.list_objects_v2(**kwargs)
            for item in page.get("Contents", []):
                key = item["Key"]
                sid = key[len(RECORD_PREFIX) :].removesuffix(".json")
                if not key.endswith(".json") or not SESSION_ID_RE.fullmatch(sid):
                    continue
                try:
                    resp = await client.get_object(Bucket=bucket, Key=key)
                    async with resp["Body"] as stream:
                        out[sid] = SessionRecord.from_bytes(await stream.read())
                except Exception as e:
                    logger.warning(
                        "Skipping unreadable session record %s: %s", sid[:8], e
                    )
            if not page.get("IsTruncated"):
                return out
            token = page.get("NextContinuationToken")

    async def put_record(self, sid: str, record: SessionRecord) -> None:
        client, bucket = await self.client()
        await client.put_object(
            Bucket=bucket, Key=self._record_key(sid), Body=record.to_bytes()
        )

    async def delete_record(self, sid: str) -> None:
        client, bucket = await self.client()
        await client.delete_object(Bucket=bucket, Key=self._record_key(sid))

    async def delete_session_data(self, sid: str) -> None:
        from src import s3_session

        await s3_session.delete(_check_sid(sid))
        _unlink_session_files(self.local_session_path(sid))

    async def has_session_data(self, sid: str) -> bool:
        from src import s3_session

        if self.local_session_path(sid).is_file():
            return True
        return await s3_session.exists(_check_sid(sid))


def build_store(session_dir: Path, *, s3: bool, lease_ttl: float) -> SessionStore:
    if s3:
        return S3Store(session_dir, lease_ttl)
    return LocalStore(session_dir)
