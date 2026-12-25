"""Two-step verification: the password rides X-Telegram-Password on the
pairing calls, is used once after the scan, and is never stored or logged."""

from __future__ import annotations

import logging

from telethon.errors import SessionPasswordNeededError

from src.hosted.gateway import HostedGatewayMiddleware
from tests.hosted.conftest import (
    GATEWAY_KEY,
    SID_A,
    TOKEN_A,
    call_tool,
    headers,
    result_data,
)
from tests.hosted.fakes import FakeTelethonClient

PASSWORD = "correct horse battery"
PW = {"X-Telegram-Password": PASSWORD}


def _stored(harness, sid: str) -> bool:
    if harness.s3 is not None:
        return f"{sid}.session" in harness.s3.objects
    return (harness.dir / f"{sid}.session").is_file()


def _scan_needs_password(c) -> FakeTelethonClient:
    client = FakeTelethonClient.instances[-1]
    c.portal.call(client.complete_scan, SessionPasswordNeededError(request=None))
    return client


def _assert_nowhere(harness, caplog, secret: str) -> None:
    assert secret not in caplog.text
    for p in harness.dir.rglob("*"):
        assert secret not in p.name
        if p.is_file():
            assert secret.encode() not in p.read_bytes()
    if harness.s3 is not None:
        for key, data in harness.s3.objects.items():
            assert secret not in key
            assert secret.encode() not in data


def test_password_header_pairs_an_account_with_two_step(harness, caplog):
    caplog.set_level(logging.DEBUG)
    with harness.client() as c:
        started = result_data(call_tool(c, "pairing_start", extra_headers=PW))
        assert started["status"] == "awaiting_scan"
        client = _scan_needs_password(c)
        state = result_data(
            call_tool(c, "pairing_complete", {"wait_seconds": 5}, extra_headers=PW)
        )
        assert state["status"] == "success", state
        assert client.passwords_tried == [PASSWORD]
        assert harness.runtime.registry.is_paired(SID_A)
        assert _stored(harness, SID_A)
        # Dropped as soon as the pairing ended.
        assert not harness.runtime.pairing.has_password(SID_A)
    _assert_nowhere(harness, caplog, PASSWORD)


def test_password_sent_only_on_pairing_complete_is_used(harness):
    with harness.client() as c:
        result_data(call_tool(c, "pairing_start"))
        # Offered while the pairing waits for the scan.
        result_data(
            call_tool(c, "pairing_complete", {"wait_seconds": 0}, extra_headers=PW)
        )
        client = _scan_needs_password(c)
        state = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 5}))
        assert state["status"] == "success", state
        assert client.passwords_tried == [PASSWORD]


def test_wrong_password_is_reported_and_nothing_is_stored(harness, caplog):
    caplog.set_level(logging.DEBUG)
    wrong = "not the password 123"
    with harness.client() as c:
        result_data(
            call_tool(c, "pairing_start", extra_headers={"X-Telegram-Password": wrong})
        )
        client = _scan_needs_password(c)
        state = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 5}))
        assert state["status"] == "password_invalid"
        assert state["hint"] == "pet name"
        # Tried exactly once: Telegram rate-limits wrong guesses.
        assert client.passwords_tried == [wrong]
        assert not harness.runtime.registry.is_paired(SID_A)
        assert not _stored(harness, SID_A)
        assert not list(harness.dir.glob("pairing-*"))
        assert not harness.runtime.pairing.has_password(SID_A)
    _assert_nowhere(harness, caplog, wrong)


def test_without_password_two_step_is_reported(harness):
    with harness.client() as c:
        result_data(call_tool(c, "pairing_start"))
        _scan_needs_password(c)
        state = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 5}))
        assert state["status"] == "password_required"
        assert "X-Telegram-Password" in state["message"]


def test_password_is_ignored_for_a_paired_session(harness):
    with harness.client() as c:
        result_data(call_tool(c, "pairing_start"))
        c.portal.call(FakeTelethonClient.instances[-1].complete_scan)
        assert (
            result_data(call_tool(c, "pairing_complete", {"wait_seconds": 5}))["status"]
            == "success"
        )
        call_tool(c, "pairing_complete", {"wait_seconds": 0}, extra_headers=PW)
        assert not harness.runtime.pairing.has_password(SID_A)


def test_password_expires_with_the_pairing_window(harness):
    with harness.client() as c:
        harness.runtime.pairing._ttl = 0.2
        call_tool(c, "pairing_complete", {"wait_seconds": 0}, extra_headers=PW)
        assert harness.runtime.pairing.has_password(SID_A)
        c.portal.call(_sleep, 0.3)
        assert not harness.runtime.pairing.has_password(SID_A)
        c.portal.call(harness.runtime.pairing.sweep)
        assert SID_A not in harness.runtime.pairing._passwords


def test_session_close_drops_an_offered_password(harness):
    with harness.client() as c:
        result_data(call_tool(c, "pairing_start", extra_headers=PW))
        result_data(call_tool(c, "session_close", {"confirm": True}))
        assert not harness.runtime.pairing.has_password(SID_A)


def test_invalid_password_header_is_refused(harness):
    with harness.client() as c:
        h = {**headers(), "X-Telegram-Password": "x" * 1025}
        resp = c.post("/v1/mcp", headers=h, json={})
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_password_header"


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


async def test_password_header_never_reaches_the_app():
    seen: list[list[tuple[bytes, bytes]]] = []
    offered: list[tuple[str, str]] = []

    async def app(scope, receive, send):
        seen.append(list(scope["headers"]))
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    class _Registry:
        def __init__(self, paired: bool) -> None:
            self.paired = paired

        async def ensure(self, sid):
            return object(), False

        def get(self, sid):
            return object()

        def is_paired(self, sid):
            return self.paired

        async def touch(self, sid):
            pass

    class _Pairing:
        def offer_password(self, sid, pw):
            offered.append((sid, pw))

    class _Runtime:
        state = "ready"
        ready = True
        pairing = _Pairing()

        def __init__(self, paired: bool) -> None:
            self.registry = _Registry(paired)

    async def send(message):
        pass

    async def receive():
        return {"type": "http.request", "body": b""}

    # Unpaired on MCP (offered), paired on MCP (ignored), and another route.
    for path, paired in (
        ("/v1/mcp", False),
        ("/v1/mcp", True),
        ("/v1/attachments/x", True),
    ):
        mw = HostedGatewayMiddleware(app, _Runtime(paired), GATEWAY_KEY)
        await mw(
            {
                "type": "http",
                "method": "POST",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [
                    (b"x-gateway-key", GATEWAY_KEY.encode()),
                    (b"authorization", f"Bearer {TOKEN_A}".encode()),
                    (b"X-Telegram-Password", PASSWORD.encode()),
                ],
            },
            receive,
            send,
        )
    assert len(seen) == 3
    for hdrs in seen:
        assert all(k.lower() != b"x-telegram-password" for k, _ in hdrs)
    assert offered == [(SID_A, PASSWORD)]
