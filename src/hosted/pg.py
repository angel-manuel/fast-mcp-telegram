"""Postgres storage for hosted mode, selected by ``DATABASE_URL``.

Session records and Telethon session files live in two tables. The owner lock
is a session-level advisory lock on the one connection every query goes
through: if that connection drops, Postgres releases the lock and every later
write fails. A process that lost the lock cannot write behind the new owner's
back.

Upstream's storage hooks are the module functions of ``src.s3_session``
(``download``, ``upload``, ``delete``, ``exists``, ``health_check`` …), found by
attribute lookup at each call. ``install`` points them at this store, so
upstream's own load, write-back on eviction, and shutdown paths store sessions
in Postgres without changes to upstream files.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from pathlib import Path
from typing import Any

from src.hosted.store import (
    LockHeldError,
    SessionRecord,
    _check_sid,
    _unlink_session_files,
)

logger = logging.getLogger(__name__)

# pg_try_advisory_lock(int, int): a namespace and a key, both fixed.
LOCK_CLASS = 0x6F766572  # "over"
LOCK_OBJ = 0x74676D63  # "tgmc"

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosted_sessions (
    sid TEXT PRIMARY KEY,
    created_at DOUBLE PRECISION NOT NULL,
    last_used_at DOUBLE PRECISION NOT NULL,
    paired_at DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS hosted_session_data (
    sid TEXT PRIMARY KEY,
    data BYTEA NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


class PgLock:
    """``pg_try_advisory_lock`` held by the store's connection."""

    def __init__(self, store: PgStore, ttl: float) -> None:
        self._store = store
        self._ttl = ttl
        self._timeout = ttl / 6
        self._held = False
        self._valid_until = 0.0

    @property
    def renew_interval(self) -> float:
        return self._ttl / 3

    async def try_acquire(self) -> None:
        got = await self._store.fetchval(
            "SELECT pg_try_advisory_lock($1, $2)",
            LOCK_CLASS,
            LOCK_OBJ,
            timeout=self._timeout,
        )
        if not got:
            raise LockHeldError("advisory lock held by another process")
        self._held = True
        self._valid_until = time.monotonic() + self._ttl - self._timeout

    async def renew(self) -> bool:
        """Confirm the connection is up and still holds the lock."""
        if not self._held:
            return False
        if self._store.closed:
            self._held = False
            return False
        started = time.monotonic()
        try:
            held = await self._store.fetchval(
                "SELECT count(*) > 0 FROM pg_locks WHERE locktype = 'advisory'"
                " AND pid = pg_backend_pid() AND granted"
                " AND classid = $1 AND objid = $2 AND objsubid = 2",
                LOCK_CLASS,
                LOCK_OBJ,
                timeout=self._timeout,
            )
        except Exception as e:
            if self._store.closed or time.monotonic() >= self._valid_until:
                logger.error("Advisory lock check failed: %s", type(e).__name__)
                self._held = False
                return False
            logger.warning(
                "Advisory lock check failed (%s); retrying", type(e).__name__
            )
            return True
        if not held:
            self._held = False
            return False
        self._valid_until = started + self._ttl - self._timeout
        return True

    async def release(self) -> None:
        if not self._held:
            return
        self._held = False
        with contextlib.suppress(Exception):
            await self._store.fetchval(
                "SELECT pg_advisory_unlock($1, $2)",
                LOCK_CLASS,
                LOCK_OBJ,
                timeout=self._timeout,
            )


class PgStore:
    def __init__(self, session_dir: Path, dsn: str, lease_ttl: float) -> None:
        self._dir = session_dir
        self._dsn = dsn
        self._conn: Any = None
        self._mutex = asyncio.Lock()
        self._connected_once = False
        self.lock = PgLock(self, lease_ttl)

    # -- connection -------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._conn is None or self._conn.is_closed()

    async def _connection(self) -> Any:
        if self._conn is None:
            if self._connected_once:
                # A new connection would not hold the advisory lock.
                raise ConnectionError("Postgres connection closed")
            import asyncpg

            self._conn = await asyncpg.connect(self._dsn, timeout=30)
            self._connected_once = True
        if self._conn.is_closed():
            raise ConnectionError("Postgres connection lost")
        return self._conn

    async def _run(self, method: str, query: str, *args: Any, timeout: float | None):
        async with self._mutex:
            conn = await self._connection()
            return await getattr(conn, method)(query, *args, timeout=timeout)

    async def fetchval(self, query: str, *args: Any, timeout: float | None = 30):
        return await self._run("fetchval", query, *args, timeout=timeout)

    async def fetch(self, query: str, *args: Any, timeout: float | None = 30):
        return await self._run("fetch", query, *args, timeout=timeout)

    async def execute(self, query: str, *args: Any, timeout: float | None = 30):
        return await self._run("execute", query, *args, timeout=timeout)

    async def close(self) -> None:
        async with self._mutex:
            if self._conn is not None and not self._conn.is_closed():
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._conn.close(), 5)

    # -- SessionStore -----------------------------------------------------

    async def open(self) -> None:
        await self.execute(SCHEMA)

    def local_session_path(self, sid: str) -> Path:
        return self._dir / f"{_check_sid(sid)}.session"

    async def list_records(self) -> dict[str, SessionRecord]:
        rows = await self.fetch(
            "SELECT sid, created_at, last_used_at, paired_at FROM hosted_sessions"
        )
        return {
            r["sid"]: SessionRecord(
                created_at=r["created_at"],
                last_used_at=r["last_used_at"],
                paired_at=r["paired_at"],
            )
            for r in rows
        }

    async def put_record(self, sid: str, record: SessionRecord) -> None:
        await self.execute(
            "INSERT INTO hosted_sessions (sid, created_at, last_used_at, paired_at)"
            " VALUES ($1, $2, $3, $4) ON CONFLICT (sid) DO UPDATE SET"
            " created_at = EXCLUDED.created_at,"
            " last_used_at = EXCLUDED.last_used_at,"
            " paired_at = EXCLUDED.paired_at",
            _check_sid(sid),
            record.created_at,
            record.last_used_at,
            record.paired_at,
        )

    async def delete_record(self, sid: str) -> None:
        await self.execute(
            "DELETE FROM hosted_sessions WHERE sid = $1", _check_sid(sid)
        )

    async def delete_session_data(self, sid: str) -> None:
        await self.delete_data(_check_sid(sid))
        _unlink_session_files(self.local_session_path(sid))

    async def has_session_data(self, sid: str) -> bool:
        if self.local_session_path(sid).is_file():
            return True
        return await self.data_exists(_check_sid(sid))

    # -- session files (upstream's s3_session hooks) -----------------------

    async def download(self, token: str, dest: Path) -> None:
        from src import s3_session

        data = await self.fetchval(
            "SELECT data FROM hosted_session_data WHERE sid = $1", _check_sid(token)
        )
        if not data:
            raise FileNotFoundError(f"Session {token[:8]}... not found in Postgres")
        if len(data) > s3_session.MAX_DOWNLOAD_BYTES:
            raise ValueError(
                f"Stored session too large ({len(data)} bytes, max "
                f"{s3_session.MAX_DOWNLOAD_BYTES}) for token {token[:8]}..."
            )
        tmp = dest.with_suffix(".session.tmp")
        try:
            await asyncio.to_thread(tmp.write_bytes, data)
            await asyncio.to_thread(os.rename, str(tmp), str(dest))
        finally:
            tmp.unlink(missing_ok=True)

    async def upload(self, token: str, src: Path) -> None:
        from src import s3_session

        data = await asyncio.to_thread(src.read_bytes)
        if len(data) > s3_session.MAX_UPLOAD_BYTES:
            raise ValueError(
                f"Session file too large ({len(data)} bytes, max "
                f"{s3_session.MAX_UPLOAD_BYTES}) for token {token[:8]}..."
            )
        await self.execute(
            "INSERT INTO hosted_session_data (sid, data, updated_at)"
            " VALUES ($1, $2, now()) ON CONFLICT (sid) DO UPDATE SET"
            " data = EXCLUDED.data, updated_at = now()",
            _check_sid(token),
            data,
        )

    async def delete_data(self, token: str) -> None:
        await self.execute(
            "DELETE FROM hosted_session_data WHERE sid = $1", _check_sid(token)
        )

    async def data_exists(self, token: str) -> bool:
        return bool(
            await self.fetchval(
                "SELECT EXISTS (SELECT 1 FROM hosted_session_data WHERE sid = $1)",
                _check_sid(token),
            )
        )

    async def health_check(self) -> None:
        try:
            await self.open()
        except Exception as e:
            raise RuntimeError(
                f"Postgres session storage unreachable: {type(e).__name__}"
            ) from e


def install_session_hooks(store: PgStore) -> None:
    """Route upstream's ``s3_session`` storage calls to *store*."""
    from src import s3_session

    async def health_check() -> None:
        await store.health_check()

    async def close_s3_client() -> None:
        await store.close()

    s3_session.configure = lambda bucket: None
    s3_session.health_check = health_check
    s3_session.close_s3_client = close_s3_client
    s3_session.download = store.download
    s3_session.upload = store.upload
    s3_session.delete = store.delete_data
    s3_session.exists = store.data_exists
