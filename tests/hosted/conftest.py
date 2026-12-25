"""Fixtures for hosted-mode tests: a full app over HTTP, on disk or on fake S3."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from src.client import connection
from src.config.server_config import ServerConfig, ServerMode, set_config
from src.hosted import app as hosted_app
from src.hosted.settings import hosted_settings
from src.hosted.tokens import session_id
from tests.hosted.fakes import FakeS3, FakeTelethonClient

GATEWAY_KEY = "k" * 16 + "0123456789abcdef0123"  # 36 chars
TOKEN_A = "tokenA-0123456789abcdefghijklmnopqrstuvwxyzABC"
TOKEN_B = "tokenB-ZYXWVUTSRQPONMLKJIHGFEDCBA9876543210zyx"


def _reset_upstream_state() -> None:
    connection._session_cache.clear()
    connection._creation_locks.clear()
    connection._connection_failures.clear()


class Harness:
    """Builds the hosted app the way server.py does, against one store."""

    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, s3: FakeS3 | None
    ) -> None:
        self.dir = tmp_path / "sessions"
        self.dir.mkdir(exist_ok=True)
        self.monkeypatch = monkeypatch
        self.s3 = s3
        self.env: dict[str, str] = {
            "HOSTED_MODE": "true",
            "GATEWAY_KEY": GATEWAY_KEY,
            "MAX_SESSIONS": "5",
        }

    def configure(self) -> None:
        for k in (
            "SESSION_IDLE_TTL",
            "LOCK_WAIT",
            "MAX_SESSIONS",
            "PAIRING_TTL",
            "LOCK_LEASE_TTL",
        ):
            self.monkeypatch.delenv(k, raising=False)
        for k, v in self.env.items():
            self.monkeypatch.setenv(k, v)
        hosted_settings.cache_clear()
        set_config(
            ServerConfig(
                server_mode=ServerMode.HTTP_AUTH,
                session_dir=str(self.dir),
                api_id="1",
                api_hash="x",
                s3_session_storage=self.s3 is not None,
                s3_bucket="bucket" if self.s3 is not None else "",
            )
        )
        if self.s3 is not None:
            from src import s3_session

            fake = self.s3

            async def _client() -> FakeS3:
                return fake

            self.monkeypatch.setattr(s3_session, "_get_client", _client)
            s3_session._manager._bucket = "bucket"

    def build(self) -> Any:
        """A fresh process: new FastMCP, new runtime, same store."""
        self.configure()
        _reset_upstream_state()

        @asynccontextmanager
        async def lifespan(_app: Any):
            await hosted_app.start()
            yield
            await connection.cleanup_session_cache()
            await hosted_app.stop()

        mcp = FastMCP("test", lifespan=lifespan)
        from src.server_components.attachment_routes import register_attachment_routes
        from src.server_components.health import register_health_routes
        from src.server_components.mtproto_api import register_mtproto_api_routes
        from src.server_components.server_card import register_server_card_route
        from src.server_components.tools_register import register_tools
        from src.server_components.web_setup import register_web_setup_routes

        register_health_routes(mcp)
        register_web_setup_routes(mcp)
        register_mtproto_api_routes(mcp)
        register_attachment_routes(mcp)
        register_tools(mcp)
        register_server_card_route(mcp)
        runtime = hosted_app.install(mcp)
        runtime.pairing._factory = lambda path: FakeTelethonClient(path)
        runtime._on_fatal = lambda: None
        runtime._on_lock_lost = lambda: None
        app = mcp.http_app(path="/v1/mcp", stateless_http=True)
        self.runtime = runtime
        return hosted_app.wrap_app(app)

    def client(self) -> TestClient:
        return TestClient(self.build())


@pytest.fixture
def make_harness(tmp_path, monkeypatch):
    harnesses: list[Harness] = []
    FakeTelethonClient.instances.clear()

    def _make(s3: FakeS3 | None = None) -> Harness:
        h = Harness(tmp_path, monkeypatch, s3)
        harnesses.append(h)
        return h

    yield _make
    set_config(None)
    hosted_settings.cache_clear()
    hosted_app._runtime = None
    _reset_upstream_state()


@pytest.fixture(params=["disk", "s3"])
def harness(request, make_harness):
    """Each test using this runs once on local disk and once on S3."""
    return make_harness(FakeS3() if request.param == "s3" else None)


def headers(
    token: str | None = TOKEN_A, key: str | None = GATEWAY_KEY
) -> dict[str, str]:
    h = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    if key is not None:
        h["x-gateway-key"] = key
    if token is not None:
        h["authorization"] = f"Bearer {token}"
    return h


def call_tool(
    client: TestClient,
    name: str,
    args: dict | None = None,
    token: str = TOKEN_A,
    extra_headers: dict[str, str] | None = None,
) -> dict:
    """tools/call over Streamable HTTP; returns the JSON-RPC result."""
    resp = client.post(
        "/v1/mcp",
        headers={**headers(token), **(extra_headers or {})},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args or {}},
        },
    )
    assert resp.status_code == 200, (resp.status_code, resp.text)
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:])["result"]
    return resp.json()["result"]


def result_data(result: dict) -> dict:
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    return json.loads(result["content"][0]["text"])


def result_text(result: dict) -> str:
    return " ".join(c.get("text", "") for c in result.get("content", []))


SID_A = session_id(TOKEN_A)
SID_B = session_id(TOKEN_B)
