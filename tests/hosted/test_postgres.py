"""Postgres storage (``DATABASE_URL``): sessions, records and the owner lock.

The database tests run only with ``TEST_DATABASE_URL`` pointing at a
disposable database; each drops the hosted tables first.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from src import s3_session
from src.client import connection
from src.config.server_config import ServerConfig, ServerMode, set_config
from src.hosted.pg import PgStore
from src.hosted.runtime import STARTING, Runtime
from src.hosted.settings import HostedConfigError, HostedSettings, hosted_settings
from src.hosted.store import LockHeldError, SessionRecord, _unlink_session_files
from src.hosted.tokens import session_id
from tests.hosted.conftest import (
    PG_HOOKS,
    SID_A,
    SID_B,
    TEST_DATABASE_URL,
    TOKEN_A,
    TOKEN_B,
    call_tool,
    reset_test_database,
    result_data,
    result_text,
)
from tests.hosted.fakes import FakeSessionClient, FakeTelethonClient

KEY = "k" * 40


async def _q(query: str, *args):
    import asyncpg

    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


def _qs(query: str, *args):
    return asyncio.run(_q(query, *args))


@pytest.fixture
def pg(monkeypatch):
    if not TEST_DATABASE_URL:
        pytest.skip("set TEST_DATABASE_URL to a disposable Postgres")
    reset_test_database()
    for name in PG_HOOKS:
        monkeypatch.setattr(s3_session, name, getattr(s3_session, name))
    return TEST_DATABASE_URL


@pytest.fixture
def pg_harness(pg, make_harness):
    return make_harness(database_url=pg)


@pytest.fixture
def session_clients(monkeypatch):
    opened: dict[str, FakeSessionClient] = {}

    async def build(session_path, token):
        client = FakeSessionClient()
        opened[token] = client
        return client

    monkeypatch.setattr(connection, "_build_telegram_client_for_token", build)
    return opened


def _stored_sids() -> set[str]:
    return {r["sid"] for r in _qs("SELECT sid FROM hosted_session_data")}


def _pair(c, token=TOKEN_A, user=None) -> None:
    started = result_data(call_tool(c, "pairing_start", token=token))
    assert started["status"] == "awaiting_scan"
    fake = FakeTelethonClient.instances[-1]
    if user is None:
        c.portal.call(fake.complete_scan)
    else:
        c.portal.call(fake.complete_scan, user)
    done = result_data(
        call_tool(c, "pairing_complete", {"wait_seconds": 5}, token=token)
    )
    assert done["status"] == "success", done


# --------------------------------------------------------------------------
# Through the whole app
# --------------------------------------------------------------------------


def test_pair_restart_from_postgres_only_and_close(pg_harness, session_clients):
    h = pg_harness
    with h.client() as c:
        assert h.runtime.store.__class__ is PgStore
        _pair(c)
        assert _stored_sids() == {SID_A}
        rows = _qs("SELECT sid, paired_at FROM hosted_sessions")
        assert [(r["sid"], r["paired_at"] is not None) for r in rows] == [(SID_A, True)]

    # A new instance with an empty disk: everything comes back from Postgres.
    for p in h.dir.glob("*.session*"):
        p.unlink()
    with h.client() as c:
        assert h.runtime.registry.is_paired(SID_A)
        result = call_tool(c, "get_chat_info", {"chat_id": "me"})
        assert "not_paired" not in result_text(result)
        assert list(session_clients) == [SID_A]
        assert (h.dir / f"{SID_A}.session").is_file()

        closed = result_data(call_tool(c, "session_close", {"confirm": True}))
        assert closed["closed"] is True
        assert _stored_sids() == set()
        assert _qs("SELECT sid FROM hosted_sessions") == []


def test_two_tenants_on_postgres(pg_harness, session_clients):
    bob = type(
        "U", (), {"id": 7, "username": "bob", "first_name": "Bob", "last_name": None}
    )()
    with pg_harness.client() as c:
        _pair(c)
        assert "not_paired" in result_text(
            call_tool(c, "get_chat_info", {"chat_id": "me"}, token=TOKEN_B)
        )
        _pair(c, token=TOKEN_B, user=bob)
        assert _stored_sids() == {SID_A, SID_B}
        result_data(call_tool(c, "session_close", {"confirm": True}, token=TOKEN_B))
        assert _stored_sids() == {SID_A}
        assert pg_harness.runtime.registry.is_paired(SID_A)


def test_postgres_never_sees_a_token(pg_harness, session_clients):
    with pg_harness.client() as c:
        _pair(c)
        call_tool(c, "get_chat_info", {"chat_id": "me"})
    dump = repr(_qs("SELECT * FROM hosted_sessions")) + repr(
        _qs("SELECT sid FROM hosted_session_data")
    )
    for needle in (TOKEN_A, TOKEN_A[:8]):
        assert needle not in dump


def test_a_second_instance_refuses_while_the_lock_is_held(pg_harness):
    async def scenario() -> None:
        holder = PgStore(pg_harness.dir, TEST_DATABASE_URL, lease_ttl=30)
        await holder.lock.try_acquire()
        try:
            pg_harness.env["LOCK_WAIT"] = "0"
            with pytest.raises(HostedConfigError, match="LOCK_WAIT"):
                await asyncio.to_thread(_start_client, pg_harness)
        finally:
            await holder.lock.release()
            await holder.close()

    asyncio.run(scenario())


def _start_client(h) -> None:
    with h.client():
        pass


# --------------------------------------------------------------------------
# Store and lock directly
# --------------------------------------------------------------------------


@pytest.fixture
def pg_config(pg, tmp_path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    set_config(
        ServerConfig(server_mode=ServerMode.HTTP_AUTH, session_dir=str(session_dir))
    )
    yield session_dir
    set_config(None)


async def test_lock_excludes_a_second_store_until_released(pg_config):
    a = PgStore(pg_config, TEST_DATABASE_URL, lease_ttl=30)
    b = PgStore(pg_config, TEST_DATABASE_URL, lease_ttl=30)
    await a.open()
    await a.lock.try_acquire()
    with pytest.raises(LockHeldError):
        await b.lock.try_acquire()
    assert await a.lock.renew()
    await a.lock.release()
    await b.lock.try_acquire()
    assert await b.lock.renew()
    await b.lock.release()
    await a.close()
    await b.close()


async def test_a_dropped_connection_loses_the_lock_and_cannot_write(pg_config):
    a = PgStore(pg_config, TEST_DATABASE_URL, lease_ttl=30)
    await a.open()
    await a.lock.try_acquire()
    pid = await a.fetchval("SELECT pg_backend_pid()")
    await _q("SELECT pg_terminate_backend($1)", pid)
    await asyncio.sleep(0.2)

    assert not await a.lock.renew()
    with pytest.raises(Exception):  # noqa: B017 — any failure, never a write
        await a.put_record(SID_A, SessionRecord(time.time(), time.time()))
    # It never reconnects: a new connection would not hold the lock.
    with pytest.raises(ConnectionError):
        await a.put_record(SID_A, SessionRecord(time.time(), time.time()))

    b = PgStore(pg_config, TEST_DATABASE_URL, lease_ttl=30)
    await b.lock.try_acquire()  # released by Postgres with the connection
    await b.lock.release()
    await b.close()


async def test_session_data_round_trip_and_limits(pg_config, monkeypatch):
    store = PgStore(pg_config, TEST_DATABASE_URL, lease_ttl=30)
    await store.open()
    src = pg_config / "src.bin"
    src.write_bytes(b"sqlite bytes")
    assert not await store.data_exists(SID_A)
    with pytest.raises(FileNotFoundError):
        await store.download(SID_A, pg_config / "out.session")
    await store.upload(SID_A, src)
    assert await store.data_exists(SID_A)
    dest = pg_config / "out.session"
    await store.download(SID_A, dest)
    assert dest.read_bytes() == b"sqlite bytes"
    assert not list(pg_config.glob("*.tmp"))

    monkeypatch.setattr(s3_session, "MAX_UPLOAD_BYTES", 4)
    with pytest.raises(ValueError):
        await store.upload(SID_A, src)
    monkeypatch.setattr(s3_session, "MAX_DOWNLOAD_BYTES", 4)
    with pytest.raises(ValueError):
        await store.download(SID_A, dest)

    await store.delete_data(SID_A)
    assert not await store.data_exists(SID_A)
    with pytest.raises(ValueError):
        await store.upload("not a session id", src)
    await store.close()


async def test_idle_sweep_and_restart_on_postgres(pg_config, monkeypatch):
    def runtime(**kw) -> Runtime:
        return Runtime(
            HostedSettings(enabled=True, gateway_key=KEY, **kw),
            PgStore(pg_config, TEST_DATABASE_URL, lease_ttl=30),
            session_dir=pg_config,
            s3=True,
            on_fatal=lambda: None,
            on_lock_lost=lambda: None,
        )

    from src.hosted.pg import install_session_hooks

    rt = runtime(session_idle_ttl_seconds=3600)
    install_session_hooks(rt.store)
    await rt.start()
    old, recent = (
        session_id(f"tenant-{i}-" + "x0123456789abcdefghijklmnopqrstuv")
        for i in range(2)
    )
    for sid in (old, recent):
        await rt.registry.mark_paired(sid)
        path = pg_config / f"{sid}.session"
        path.write_bytes(b"x")
        await rt.store.upload(sid, path)
    rt.registry.get(old).last_used_at = time.time() - 7200

    async def fake_log_out(sid):
        return True

    monkeypatch.setattr("src.hosted.runtime._log_out", fake_log_out)
    assert await rt.sweep() == 1
    assert not await rt.store.data_exists(old)
    assert await rt.store.data_exists(recent)

    second = runtime(lock_wait_seconds=30)
    await second.start()
    await asyncio.sleep(0.2)
    assert second.state == STARTING
    await rt.stop()
    await rt.store.close()
    assert await second.wait_ready(5)
    assert set(second.registry._records) == {recent}
    await second.stop()
    await second.store.close()
    _unlink_session_files(pg_config / f"{recent}.session")


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def _hosted_env(monkeypatch, **env) -> None:
    for k in ("DATABASE_URL", "DATABASE_URL_FILE", "S3_SESSION_STORAGE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOSTED_MODE", "true")
    monkeypatch.setenv("GATEWAY_KEY", KEY)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    hosted_settings.cache_clear()


def test_database_url_settings(monkeypatch, tmp_path):
    dsn = "postgres://u:secret@db:5432/x?sslmode=require"
    _hosted_env(monkeypatch, DATABASE_URL=dsn)
    s = hosted_settings()
    assert s.database_url == dsn
    assert "secret" not in repr(s)

    f = tmp_path / "dsn"
    f.write_text(dsn + "\n")
    _hosted_env(monkeypatch, DATABASE_URL_FILE=str(f))
    assert hosted_settings().database_url == dsn

    _hosted_env(monkeypatch, DATABASE_URL=dsn, S3_SESSION_STORAGE="true")
    with pytest.raises(HostedConfigError, match="not both"):
        hosted_settings()

    _hosted_env(monkeypatch, DATABASE_URL="mysql://x")
    with pytest.raises(HostedConfigError, match="postgres"):
        hosted_settings()
    hosted_settings.cache_clear()
