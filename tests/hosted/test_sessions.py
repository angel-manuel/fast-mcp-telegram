"""Pairing over MCP, restart, close, and two tenants that cannot see each other."""

from __future__ import annotations

import pytest
from telethon.errors import SessionPasswordNeededError

from src.client import connection
from tests.hosted.conftest import (
    SID_A,
    SID_B,
    TOKEN_B,
    call_tool,
    result_data,
    result_text,
)
from tests.hosted.fakes import FakeSessionClient, FakeTelethonClient


def _stored(harness, sid: str) -> bool:
    if harness.s3 is not None:
        return f"{sid}.session" in harness.s3.objects
    return (harness.dir / f"{sid}.session").is_file()


def _pair(c, harness, token=None) -> dict:
    kwargs = {} if token is None else {"token": token}
    started = result_data(call_tool(c, "pairing_start", **kwargs))
    assert started["status"] == "awaiting_scan"
    assert started["code"].startswith("tg://login?token=")
    fake = FakeTelethonClient.instances[-1]
    c.portal.call(fake.complete_scan)
    done = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 5}, **kwargs))
    assert done["status"] == "success", done
    return done


@pytest.fixture
def session_clients(monkeypatch):
    """Upstream's per-session client builder, faked; records which ids it opened."""
    opened: dict[str, FakeSessionClient] = {}

    async def build(session_path, token):
        client = FakeSessionClient()
        opened[token] = client
        return client

    monkeypatch.setattr(connection, "_build_telegram_client_for_token", build)
    return opened


def test_pair_restart_and_close(harness, session_clients):
    with harness.client() as c:
        done = _pair(c, harness)
        assert done["user_id"] == 42 and done["username"] == "alice"
        assert harness.runtime.registry.is_paired(SID_A)
        assert _stored(harness, SID_A)
        assert not list(harness.dir.glob("pairing-*"))

    # A new process over the same store: still paired, no pairing needed.
    with harness.client() as c:
        assert harness.runtime.registry.is_paired(SID_A)
        state = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 0}))
        assert state["status"] == "success"
        again = result_data(call_tool(c, "pairing_start"))
        assert again["status"] == "already_paired"

        result = call_tool(c, "get_chat_info", {"chat_id": "me"})
        assert "not_paired" not in result_text(result)
        assert list(session_clients) == [SID_A]

        refused = call_tool(c, "session_close", {})
        assert refused["isError"] is True
        closed = result_data(call_tool(c, "session_close", {"confirm": True}))
        assert closed == {"closed": True, "remote_logout": True}
        assert session_clients[SID_A].logged_out
        assert not _stored(harness, SID_A)
        assert harness.runtime.registry.get(SID_A) is None

        # The same token now starts over with a fresh, unpaired session.
        result = call_tool(c, "get_chat_info", {"chat_id": "me"})
        assert "not_paired" in result_text(result)
        assert not harness.runtime.registry.is_paired(SID_A)


def test_two_tenants_cannot_see_each_others_session(harness, session_clients):
    with harness.client() as c:
        _pair(c, harness)

        # B is a different session: unpaired, and nothing of A's is reachable.
        result = call_tool(c, "get_chat_info", {"chat_id": "me"}, token=TOKEN_B)
        assert "not_paired" in result_text(result)
        state = result_data(
            call_tool(c, "pairing_complete", {"wait_seconds": 0}, token=TOKEN_B)
        )
        assert state["status"] == "not_pairing"
        assert SID_B not in session_clients

        # B pairs its own account; A is untouched.
        fake_user = type(
            "U",
            (),
            {"id": 7, "username": "bob", "first_name": "Bob", "last_name": None},
        )()
        started = result_data(call_tool(c, "pairing_start", token=TOKEN_B))
        assert started["status"] == "awaiting_scan"
        c.portal.call(FakeTelethonClient.instances[-1].complete_scan, fake_user)
        done = result_data(
            call_tool(c, "pairing_complete", {"wait_seconds": 5}, token=TOKEN_B)
        )
        assert done["username"] == "bob"

        call_tool(c, "get_chat_info", {"chat_id": "me"}, token=TOKEN_B)
        call_tool(c, "get_chat_info", {"chat_id": "me"})
        assert set(session_clients) == {SID_A, SID_B}
        assert session_clients[SID_A] is not session_clients[SID_B]

        # B closing its session leaves A's in place.
        result_data(call_tool(c, "session_close", {"confirm": True}, token=TOKEN_B))
        assert not _stored(harness, SID_B)
        assert _stored(harness, SID_A)
        assert harness.runtime.registry.is_paired(SID_A)
        assert not session_clients[SID_A].logged_out


def test_qr_code_rotates_while_waiting(harness):
    with harness.client() as c:
        harness.runtime.pairing._factory = lambda p: FakeTelethonClient(p, code_ttl=0.2)
        first = result_data(call_tool(c, "pairing_start"))
        rotated = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 10}))
        assert rotated["status"] == "awaiting_scan"
        assert rotated["code"] != first["code"]


def test_two_step_verification_is_reported_not_stored(harness):
    with harness.client() as c:
        result_data(call_tool(c, "pairing_start"))
        c.portal.call(
            FakeTelethonClient.instances[-1].complete_scan,
            SessionPasswordNeededError(request=None),
        )
        state = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 5}))
        assert state["status"] == "password_required"
        assert state["hint"] == "pet name"
        assert not harness.runtime.registry.is_paired(SID_A)
        assert not _stored(harness, SID_A)
        assert not list(harness.dir.glob("pairing-*"))


def test_pairing_window_times_out(harness):
    with harness.client() as c:
        harness.runtime.pairing._ttl = 0.3
        result_data(call_tool(c, "pairing_start"))
        state = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 10}))
        assert state["status"] == "timeout"
        assert not harness.runtime.registry.is_paired(SID_A)


def test_failed_upload_does_not_pair(make_harness):
    from tests.hosted.fakes import FakeS3

    h = make_harness(FakeS3())
    with h.client() as c:
        result_data(call_tool(c, "pairing_start"))
        h.s3.fail_puts = True
        c.portal.call(FakeTelethonClient.instances[-1].complete_scan)
        state = result_data(call_tool(c, "pairing_complete", {"wait_seconds": 5}))
        h.s3.fail_puts = False
        assert state["status"] == "error"
        assert not h.runtime.registry.is_paired(SID_A)
        assert not (h.dir / f"{SID_A}.session").exists()


def test_close_works_on_an_unpaired_session(harness):
    with harness.client() as c:
        result_data(call_tool(c, "pairing_start"))
        closed = result_data(call_tool(c, "session_close", {"confirm": True}))
        assert closed == {"closed": True, "remote_logout": False}
        assert harness.runtime.pairing.get(SID_A) is None
        assert not list(harness.dir.glob("pairing-*"))


def test_pairing_works_when_the_session_dir_does_not_exist(harness):
    """Telethon's working copies need SESSION_DIR on every backend, and a fresh
    container (``/tmp/sessions`` on Cloud Run) starts without it."""
    harness.dir.rmdir()
    with harness.client() as c:
        started = result_data(call_tool(c, "pairing_start"))
        assert started["status"] == "awaiting_scan"
        assert harness.dir.stat().st_mode & 0o777 == 0o700
