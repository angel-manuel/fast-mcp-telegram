"""Gateway key, disabled routes, lazy sessions, limits, quiet health, token hashing."""

from __future__ import annotations

import hmac
import logging

import pytest

from src.hosted import gateway as gateway_mod
from tests.hosted.conftest import (
    GATEWAY_KEY,
    SID_A,
    TOKEN_A,
    TOKEN_B,
    call_tool,
    headers,
    result_text,
)

KEYED_ROUTES = [
    ("POST", "/v1/mcp"),
    ("POST", "/mcp"),
    ("POST", "/mtproto-api/messages.GetDialogs"),
    ("POST", "/mtproto-api/v1/messages.GetDialogs"),
    ("GET", "/v1/attachments/ticket/file.jpg"),
    ("GET", "/.well-known/mcp"),
    ("GET", "/.well-known/mcp/server-card.json"),
    ("GET", "/setup"),
    ("GET", "/download-config/abc"),
    ("POST", "/v1/url_auth/abc/mcp"),
    ("GET", "/anything-else"),
]


@pytest.mark.parametrize(("method", "path"), KEYED_ROUTES)
@pytest.mark.parametrize(
    "key", [None, "", "wrong" * 8, GATEWAY_KEY[:-1], GATEWAY_KEY + "x"]
)
def test_every_route_but_health_needs_the_gateway_key(make_harness, method, path, key):
    with make_harness().client() as c:
        resp = c.request(method, path, headers=headers(TOKEN_A, key))
    assert resp.status_code == 401
    assert resp.json()["error"] == "gateway_key"


def test_gateway_key_is_compared_in_constant_time(make_harness, monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(gateway_mod.hmac, "compare_digest", spy)
    with make_harness().client() as c:
        c.get("/.well-known/mcp", headers=headers(None, "nope"))
    assert calls == [(b"nope", GATEWAY_KEY.encode())]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/setup"),
        ("POST", "/setup/qr"),
        ("POST", "/setup/delete"),
        ("GET", "/download-config/abc"),
        ("POST", "/v1/url_auth/abc/mcp"),
    ],
)
def test_setup_pages_and_url_auth_are_gone(make_harness, method, path):
    with make_harness().client() as c:
        resp = c.request(method, path, headers=headers(None))
    assert resp.status_code == 404


def test_well_known_works_with_the_key(make_harness):
    with make_harness().client() as c:
        resp = c.get("/.well-known/mcp/server-card.json", headers=headers(None))
    assert resp.status_code == 200


@pytest.mark.parametrize("path", ["/health", "/healthz"])
def test_health_is_quiet_and_needs_no_key(harness, path):
    with harness.client() as c:
        call_tool(c, "pairing_complete", {"wait_seconds": 0})
        resp = c.get(path)
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert SID_A[:8] not in resp.text


def test_mcp_is_also_served_at_slash_mcp(harness):
    with harness.client() as c:
        resp = c.post(
            "/mcp",
            headers=headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert resp.status_code == 200
        assert "pairing_start" in resp.text
        assert harness.runtime.registry.get(SID_A) is not None


@pytest.mark.parametrize(
    "auth",
    [
        "Bearer short",
        "Bearer " + "a" * 40,
        "Bearer " + "x/" * 20,
        "Basic " + TOKEN_A,
        "Bearer " + "ab" * 300,
    ],
)
def test_malformed_tokens_are_refused(make_harness, auth):
    with make_harness().client() as c:
        h = headers(None)
        h["authorization"] = auth
        resp = c.post("/v1/mcp", headers=h, json={})
    assert resp.status_code == 401
    assert resp.json()["error"] == "invalid_token"


def test_mcp_without_bearer_is_refused(make_harness):
    with make_harness().client() as c:
        resp = c.post("/v1/mcp", headers=headers(None), json={})
    assert resp.status_code == 401
    assert resp.json()["error"] == "bearer_token"


def test_unknown_token_creates_an_unpaired_session(harness):
    with harness.client() as c:
        result = call_tool(c, "get_chat_info", {"chat_id": "me"})
        assert result["isError"] is True
        assert "not_paired" in result_text(result)
        record = harness.runtime.registry.get(SID_A)
        assert record is not None and not record.paired


def test_other_routes_never_create_sessions(harness):
    with harness.client() as c:
        resp = c.post("/mtproto-api/help.GetConfig", headers=headers(TOKEN_A), json={})
        assert resp.status_code == 401
        assert resp.json()["error"] == "unknown_session"
        assert len(harness.runtime.registry) == 0


def test_other_routes_refuse_unpaired_sessions(harness):
    with harness.client() as c:
        call_tool(c, "pairing_complete", {"wait_seconds": 0})
        resp = c.post("/mtproto-api/help.GetConfig", headers=headers(TOKEN_A), json={})
        assert resp.status_code == 403
        assert resp.json()["error"] == "not_paired"
        assert not list(harness.dir.glob("*.session"))


def test_session_limit(harness):
    harness.env["MAX_SESSIONS"] = "2"
    tokens = [f"tenant{i}-0123456789abcdefghijklmnopqrstuvwxyz" for i in range(3)]
    with harness.client() as c:
        for t in tokens[:2]:
            call_tool(c, "pairing_complete", {"wait_seconds": 0}, token=t)
        resp = c.post(
            "/v1/mcp",
            headers=headers(tokens[2]),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert resp.status_code == 503
        assert resp.json()["error"] == "session_limit"
        # Existing sessions keep working.
        call_tool(c, "pairing_complete", {"wait_seconds": 0}, token=tokens[0])


def test_raw_token_is_never_stored_or_logged(harness, caplog):
    caplog.set_level(logging.DEBUG)
    with harness.client() as c:
        call_tool(c, "pairing_start")
        call_tool(c, "pairing_complete", {"wait_seconds": 0})
        call_tool(c, "get_messages", {"chat_id": "me"})
        call_tool(c, "pairing_complete", {"wait_seconds": 0}, token=TOKEN_B)

    for token in (TOKEN_A, TOKEN_B):
        for needle in (token, token[:8]):
            assert needle not in caplog.text
            for p in harness.dir.rglob("*"):
                assert needle not in p.name
                if p.is_file():
                    assert needle.encode() not in p.read_bytes()
            if harness.s3 is not None:
                for key, data in harness.s3.objects.items():
                    assert needle not in key
                    assert needle.encode() not in data
    names = {p.name for p in (harness.dir / "hosted").glob("*.json")}
    if harness.database_url:
        assert SID_A in harness.runtime.registry._records  # checked in test_postgres
    elif harness.s3 is None:
        assert f"{SID_A}.json" in names
    else:
        assert f"hosted/{SID_A}.json" in harness.s3.objects


def test_requests_wait_for_the_store_lock(make_harness):
    h = make_harness()
    h.env["LOCK_WAIT"] = "1m"
    first = h.client()
    with first:
        second = h.client()
        with second:
            assert second.get("/health").json() == {"status": "starting"}
            resp = second.post("/v1/mcp", headers=headers(), json={})
            assert resp.status_code == 503
            assert resp.json()["error"] == "starting"


async def test_disabled_paths_are_redacted_for_the_access_log(make_harness):
    """uvicorn logs scope["path"]; a token in /v1/url_auth/<token> must not reach it."""
    h = make_harness()
    app = h.build()
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(msg):
        sent.append(msg)

    for key in (None, GATEWAY_KEY):
        scope = {
            "type": "http",
            "method": "POST",
            "path": f"/v1/url_auth/{TOKEN_A}/mcp",
            "raw_path": f"/v1/url_auth/{TOKEN_A}/mcp".encode(),
            "query_string": f"t={TOKEN_A}".encode(),
            "headers": [] if key is None else [(b"x-gateway-key", key.encode())],
        }
        await app(scope, receive, send)
        assert TOKEN_A not in scope["path"]
        assert TOKEN_A.encode() not in scope["raw_path"]
        assert scope["query_string"] == b""
