"""Test doubles for hosted mode: an S3 bucket and a Telethon QR login."""
# ruff: noqa: N803  (argument names mirror the boto3 S3 API)

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import sqlite3
import time
from pathlib import Path
from typing import Any, ClassVar

from botocore.exceptions import ClientError


def _client_error(code: str, status: int) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "op",
    )


class _Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self) -> bytes:
        return self._data

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> _Body:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class FakeS3:
    """In-memory bucket with S3's conditional-write semantics."""

    def __init__(self, *, honor_conditions: bool = True, page_size: int = 2) -> None:
        self.objects: dict[str, bytes] = {}
        self.honor_conditions = honor_conditions
        self.page_size = page_size
        self.fail_puts = False

    @staticmethod
    def _etag(data: bytes) -> str:
        return '"' + hashlib.md5(data).hexdigest() + '"'

    async def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        IfNoneMatch: str | None = None,
        IfMatch: str | None = None,
        **_: Any,
    ) -> dict:
        if self.fail_puts:
            raise _client_error("InternalError", 500)
        if self.honor_conditions:
            if IfNoneMatch == "*" and Key in self.objects:
                raise _client_error("PreconditionFailed", 412)
            if IfMatch is not None and (
                Key not in self.objects or self._etag(self.objects[Key]) != IfMatch
            ):
                raise _client_error("PreconditionFailed", 412)
        self.objects[Key] = bytes(Body)
        return {"ETag": self._etag(self.objects[Key])}

    async def get_object(self, *, Bucket: str, Key: str) -> dict:
        if Key not in self.objects:
            raise _client_error("NoSuchKey", 404)
        data = self.objects[Key]
        return {
            "Body": _Body(data),
            "ETag": self._etag(data),
            "ContentLength": len(data),
        }

    async def head_object(self, *, Bucket: str, Key: str) -> dict:
        if Key not in self.objects:
            raise _client_error("404", 404)
        return {"ContentLength": len(self.objects[Key])}

    async def delete_object(self, *, Bucket: str, Key: str) -> dict:
        self.objects.pop(Key, None)
        return {}

    async def head_bucket(self, *, Bucket: str) -> dict:
        return {}

    async def list_objects_v2(
        self, *, Bucket: str, Prefix: str = "", ContinuationToken: str | None = None
    ) -> dict:
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start : start + self.page_size]
        out: dict[str, Any] = {"Contents": [{"Key": k} for k in page]}
        if start + self.page_size < len(keys):
            out["IsTruncated"] = True
            out["NextContinuationToken"] = str(start + self.page_size)
        return out


class FakeUser:
    def __init__(self, uid: int = 42, username: str = "alice") -> None:
        self.id = uid
        self.username = username
        self.first_name = "Alice"
        self.last_name = None


class FakeQR:
    def __init__(self, client: FakeTelethonClient) -> None:
        self._client = client
        self.rotations = 0
        self._set_code()

    def _set_code(self) -> None:
        self.url = f"tg://login?token=fake{self.rotations}"
        self.expires = dt.datetime.now(dt.UTC) + dt.timedelta(
            seconds=self._client.code_ttl
        )

    async def recreate(self) -> None:
        self.rotations += 1
        self._set_code()

    async def wait(self, timeout: float | None = None) -> Any:
        try:
            outcome = await asyncio.wait_for(self._client.scan.wait(), timeout)
        except TimeoutError:
            raise TimeoutError from None
        del outcome
        if isinstance(self._client.scan_result, BaseException):
            raise self._client.scan_result
        return self._client.scan_result


class FakeTelethonClient:
    """Stands in for the temporary TelegramClient used while pairing."""

    instances: ClassVar[list[FakeTelethonClient]] = []

    def __init__(self, session_path: Path, *, code_ttl: float = 30) -> None:
        self.session_path = Path(session_path)
        self.code_ttl = code_ttl
        self.connected = False
        self.scan = asyncio.Event()
        self.scan_result: Any = FakeUser()
        self.password = "correct horse battery"
        self.passwords_tried: list[str] = []
        FakeTelethonClient.instances.append(self)

    async def connect(self) -> None:
        self.connected = True
        conn = sqlite3.connect(self.session_path)
        conn.execute("create table if not exists sessions (dc_id integer)")
        conn.commit()
        conn.close()

    def is_connected(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self.connected = False

    async def qr_login(self) -> FakeQR:
        self.qr = FakeQR(self)
        return self.qr

    async def __call__(self, request: Any) -> Any:
        class _Pw:
            hint = "pet name"

        return _Pw()

    async def sign_in(self, *, password: str) -> Any:
        """Two-step verification after a scan: Telethon's SRP check."""
        from telethon.errors import PasswordHashInvalidError

        self.passwords_tried.append(password)
        if password != self.password:
            raise PasswordHashInvalidError(request=None)
        return FakeUser()

    def complete_scan(self, result: Any = None) -> None:
        if result is not None:
            self.scan_result = result
        self.scan.set()


class FakeSessionClient:
    """Stands in for upstream's per-session TelegramClient once paired."""

    def __init__(self) -> None:
        self.connected = True
        self.logged_out = False
        self.disconnects = 0

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False
        self.disconnects += 1

    async def log_out(self) -> bool:
        self.logged_out = True
        self.connected = False
        return True


def wait_until(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")
