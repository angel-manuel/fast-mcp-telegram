"""In-memory view of the hosted sessions, written through to the store.

Only the process holding the owner lock serves sessions, so its memory is the
authority while it runs; the store is what the next owner starts from.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from src.hosted.store import SessionRecord, SessionStore


class SessionLimitError(Exception):
    """Creating another session would exceed MAX_SESSIONS."""


class Registry:
    def __init__(
        self,
        store: SessionStore,
        *,
        max_sessions: int,
        touch_interval: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._max = max_sessions
        self._touch_interval = touch_interval
        self._clock = clock
        self._records: dict[str, SessionRecord] = {}
        # last_used_at as last persisted, to throttle writes
        self._persisted_use: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        records = await self._store.list_records()
        async with self._lock:
            self._records = records
            self._persisted_use = {sid: r.last_used_at for sid, r in records.items()}

    def __len__(self) -> int:
        return len(self._records)

    def get(self, sid: str) -> SessionRecord | None:
        return self._records.get(sid)

    def is_paired(self, sid: str) -> bool:
        record = self._records.get(sid)
        return record is not None and record.paired

    async def ensure(self, sid: str) -> tuple[SessionRecord, bool]:
        """Return the session for *sid*, creating an unpaired one if unknown."""
        if (record := self._records.get(sid)) is not None:
            return record, False
        async with self._lock:
            if (record := self._records.get(sid)) is not None:
                return record, False
            if len(self._records) >= self._max:
                raise SessionLimitError
            now = self._clock()
            record = SessionRecord(created_at=now, last_used_at=now)
            await self._store.put_record(sid, record)
            self._records[sid] = record
            self._persisted_use[sid] = now
            return record, True

    async def touch(self, sid: str) -> None:
        """Record a use; persisted at most once per touch interval."""
        record = self._records.get(sid)
        if record is None:
            return
        now = self._clock()
        record.last_used_at = now
        if now - self._persisted_use.get(sid, 0.0) < self._touch_interval:
            return
        # Serialised with mark_paired / forget, so a stale write can neither
        # drop paired_at nor bring back a record that was just deleted.
        async with self._lock:
            if self._records.get(sid) is not record:
                return
            self._persisted_use[sid] = now
            await self._store.put_record(sid, record)

    async def mark_paired(self, sid: str) -> None:
        async with self._lock:
            record = self._records.get(sid)
            now = self._clock()
            if record is None:
                record = SessionRecord(created_at=now, last_used_at=now)
                self._records[sid] = record
            record.paired_at = now
            record.last_used_at = now
            self._persisted_use[sid] = now
            await self._store.put_record(sid, record)

    async def forget(self, sid: str) -> None:
        async with self._lock:
            self._records.pop(sid, None)
            self._persisted_use.pop(sid, None)
            await self._store.delete_record(sid)

    def idle(self, ttl: float) -> list[str]:
        """Sessions past *ttl*: paired ones by last use, unpaired by creation."""
        if ttl <= 0:
            return []
        now = self._clock()
        return [
            sid
            for sid, r in self._records.items()
            if now - (r.last_used_at if r.paired else r.created_at) > ttl
        ]
