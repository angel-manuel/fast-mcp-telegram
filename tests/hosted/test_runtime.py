"""Owner lock, idle cleanup, connection limits, settings and token shape."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest

from src import s3_session
from src.client import connection
from src.config.server_config import ServerConfig, ServerMode, set_config
from src.hosted.runtime import READY, STARTING, Runtime
from src.hosted.settings import HostedConfigError, HostedSettings, parse_duration
from src.hosted.store import (
    LOCK_KEY,
    LocalStore,
    LockHeldError,
    S3Store,
    SessionRecord,
)
from src.hosted.tokens import session_id, valid_token_shape
from tests.hosted.conftest import SID_A, SID_B, TOKEN_A
from tests.hosted.fakes import FakeS3, FakeSessionClient

KEY = "k" * 40


def _settings(**kw) -> HostedSettings:
    return HostedSettings(enabled=True, gateway_key=KEY, **kw)


@pytest.fixture(params=["disk", "s3"])
def backend(request, tmp_path, monkeypatch):
    """Returns make_store(); every store made shares one disk dir or one bucket."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    s3 = request.param == "s3"
    fake = FakeS3()
    set_config(
        ServerConfig(
            server_mode=ServerMode.HTTP_AUTH,
            session_dir=str(session_dir),
            s3_session_storage=s3,
            s3_bucket="bucket" if s3 else "",
        )
    )
    if s3:

        async def _client():
            return fake

        monkeypatch.setattr(s3_session, "_get_client", _client)
        s3_session._manager._bucket = "bucket"

    def make_store(lease_ttl: float = 30):
        return S3Store(session_dir, lease_ttl) if s3 else LocalStore(session_dir)

    make_store.dir = session_dir
    make_store.s3 = fake if s3 else None
    yield make_store
    set_config(None)
    connection._session_cache.clear()
    connection._creation_locks.clear()


def _runtime(backend, settings=None, on_fatal=None, **store_kw) -> Runtime:
    return Runtime(
        settings or _settings(),
        backend(**store_kw),
        session_dir=backend.dir,
        s3=backend.s3 is not None,
        on_fatal=on_fatal or (lambda: None),
        on_lock_lost=lambda: None,
    )


# --------------------------------------------------------------------------
# One owner per session store
# --------------------------------------------------------------------------


async def test_second_copy_without_lock_wait_refuses_to_start(backend):
    first = _runtime(backend)
    await first.start()
    second = _runtime(backend)
    with pytest.raises(HostedConfigError, match="LOCK_WAIT"):
        await second.start()
    await first.stop()


async def test_second_copy_waits_then_takes_over(backend):
    first = _runtime(backend)
    await first.start()
    await first.registry.mark_paired(SID_A)

    second = _runtime(backend, _settings(lock_wait_seconds=30))
    await second.start()
    await asyncio.sleep(0.2)
    assert second.state == STARTING  # still waiting: never serves alongside

    await first.stop()  # rolling deploy: the old revision exits
    assert await second.wait_ready(5)
    assert second.registry.is_paired(SID_A)
    await second.stop()


async def test_lock_wait_runs_out(backend):
    first = _runtime(backend)
    await first.start()
    fatal = []
    second = _runtime(
        backend, _settings(lock_wait_seconds=0.3), on_fatal=lambda: fatal.append(1)
    )
    await second.start()
    await asyncio.sleep(1.5)
    assert fatal == [1]
    assert second.state == STARTING
    await second.stop()
    await first.stop()


async def test_expired_s3_lease_is_taken_over(tmp_path, monkeypatch):
    fake = FakeS3()

    async def _client():
        return fake

    monkeypatch.setattr(s3_session, "_get_client", _client)
    s3_session._manager._bucket = "bucket"
    fake.objects[LOCK_KEY] = json.dumps(
        {"owner": "crashed", "expires_at": time.time() - 60}
    ).encode()
    store = S3Store(tmp_path, 30)
    await store.lock.try_acquire()
    assert json.loads(fake.objects[LOCK_KEY])["owner"] != "crashed"


async def test_lost_s3_lease_drops_every_connection(tmp_path, monkeypatch):
    fake = FakeS3()

    async def _client():
        return fake

    monkeypatch.setattr(s3_session, "_get_client", _client)
    s3_session._manager._bucket = "bucket"
    set_config(
        ServerConfig(
            server_mode=ServerMode.HTTP_AUTH,
            session_dir=str(tmp_path),
            s3_session_storage=True,
            s3_bucket="bucket",
        )
    )
    fatal = []
    rt = Runtime(
        _settings(),
        S3Store(tmp_path, 30),
        session_dir=tmp_path,
        s3=True,
        on_lock_lost=lambda: fatal.append(1),
    )
    await rt.start()
    client = FakeSessionClient()
    connection._session_cache[SID_A] = (client, time.time())

    # Another process overwrote the lease (e.g. after a long pause here).
    fake.objects[LOCK_KEY] = b'{"owner": "other", "expires_at": 9999999999}'
    assert await rt.store.lock.renew() is False
    await rt._lock_lost()

    assert fatal == [1]
    assert not client.connected
    assert SID_A not in connection._session_cache
    assert f"{SID_A}.session" not in fake.objects  # nothing written back
    set_config(None)


async def test_s3_backend_without_conditional_writes_is_refused(tmp_path, monkeypatch):
    fake = FakeS3(honor_conditions=False)

    async def _client():
        return fake

    monkeypatch.setattr(s3_session, "_get_client", _client)
    s3_session._manager._bucket = "bucket"
    with pytest.raises(HostedConfigError, match="If-None-Match"):
        await S3Store(tmp_path, 30).open()
    assert not [k for k in fake.objects if "probe" in k]


# --------------------------------------------------------------------------
# Idle cleanup, by real last use, in both storage modes
# --------------------------------------------------------------------------


async def test_idle_sessions_are_deleted(backend, monkeypatch):
    rt = _runtime(backend, _settings(session_idle_ttl_seconds=3600))
    await rt.start()
    now = time.time()
    old, recent, fresh_unpaired, stale_unpaired = (
        session_id(f"tenant-{i}-" + "x0123456789abcdefghijklmnopqrstuv")
        for i in range(4)
    )
    for sid in (old, recent):
        await rt.registry.mark_paired(sid)
        (backend.dir / f"{sid}.session").write_bytes(b"x")
        if backend.s3 is not None:
            backend.s3.objects[f"{sid}.session"] = b"x"
    await rt.registry.ensure(fresh_unpaired)
    await rt.registry.ensure(stale_unpaired)

    rt.registry.get(old).last_used_at = now - 7200
    rt.registry.get(recent).created_at = now - 86400 * 30  # old, but used just now
    rt.registry.get(stale_unpaired).created_at = now - 7200
    rt.registry.get(stale_unpaired).last_used_at = now  # unpaired: counts from creation

    logged_out = []

    async def fake_log_out(sid):
        logged_out.append(sid)
        return True

    monkeypatch.setattr("src.hosted.runtime._log_out", fake_log_out)
    assert await rt.sweep() == 2
    assert logged_out == [old]
    assert rt.registry.get(old) is None and rt.registry.get(stale_unpaired) is None
    assert (
        rt.registry.get(recent) is not None
        and rt.registry.get(fresh_unpaired) is not None
    )
    assert not (backend.dir / f"{old}.session").exists()
    if backend.s3 is not None:
        assert f"{old}.session" not in backend.s3.objects
        assert f"hosted/{old}.json" not in backend.s3.objects
        assert f"{recent}.session" in backend.s3.objects

    # What survives is what the next owner sees.
    await rt.stop()
    rt2 = _runtime(backend)
    await rt2.start()
    assert set(rt2.registry._records) == {recent, fresh_unpaired}
    await rt2.stop()


async def test_last_use_survives_a_restart(backend):
    rt = _runtime(backend, _settings(touch_interval_seconds=0))
    await rt.start()
    await rt.registry.mark_paired(SID_A)
    rt.registry._clock = lambda: 2_000_000_000.0
    await rt.registry.touch(SID_A)
    await rt.stop()

    rt2 = _runtime(backend)
    await rt2.start()
    assert rt2.registry.get(SID_A).last_used_at == 2_000_000_000.0
    await rt2.stop()


async def test_no_ttl_means_no_cleanup(backend):
    rt = _runtime(backend)
    await rt.start()
    await rt.registry.ensure(SID_A)
    rt.registry.get(SID_A).created_at = 0
    assert await rt.sweep() == 0
    await rt.stop()


# --------------------------------------------------------------------------
# max_active_sessions: going over it disconnects, never loses a session
# --------------------------------------------------------------------------


def _sqlite_file(path):
    conn = sqlite3.connect(path)
    conn.execute("create table if not exists sessions (dc_id integer)")
    conn.commit()
    conn.close()


async def test_exceeding_max_active_sessions_only_disconnects(backend, monkeypatch):
    from src.config.server_config import cfg

    cfg().max_active_sessions = 1
    rt = _runtime(backend)
    await rt.start()
    for sid in (SID_A, SID_B):
        path = backend.dir / f"{sid}.session"
        _sqlite_file(path)
        if backend.s3 is not None:
            await s3_session.upload(sid, path)
            path.unlink()
        await rt.registry.mark_paired(sid)

    built: list[tuple[str, FakeSessionClient]] = []

    async def build(session_path, token):
        assert session_path.is_file()
        client = FakeSessionClient()
        built.append((token, client))
        return client

    monkeypatch.setattr(connection, "_build_telegram_client_for_token", build)

    a = await connection._get_client_by_token(SID_A)
    await connection._get_client_by_token(SID_B)  # evicts A
    assert not a.connected
    assert list(connection._session_cache) == [SID_B]
    assert rt.registry.is_paired(SID_A)
    if backend.s3 is not None:
        assert f"{SID_A}.session" in backend.s3.objects
    else:
        assert (backend.dir / f"{SID_A}.session").is_file()

    again = await connection._get_client_by_token(SID_A)  # comes back intact
    assert again is not a and again.connected
    assert [t for t, _ in built] == [SID_A, SID_B, SID_A]
    await rt.stop()


# --------------------------------------------------------------------------
# Settings and tokens
# --------------------------------------------------------------------------


def test_hosted_mode_refuses_to_start_without_a_gateway_key(monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "true")
    monkeypatch.delenv("GATEWAY_KEY", raising=False)
    monkeypatch.delenv("GATEWAY_KEY_FILE", raising=False)
    with pytest.raises(HostedConfigError, match="GATEWAY_KEY"):
        HostedSettings.from_env()
    monkeypatch.setenv("GATEWAY_KEY", "short")
    with pytest.raises(HostedConfigError, match="at least 32"):
        HostedSettings.from_env()


def test_gateway_key_from_file(monkeypatch, tmp_path):
    f = tmp_path / "key"
    f.write_text(KEY + "\n")
    monkeypatch.setenv("HOSTED_MODE", "1")
    monkeypatch.delenv("GATEWAY_KEY", raising=False)
    monkeypatch.setenv("GATEWAY_KEY_FILE", str(f))
    assert HostedSettings.from_env().gateway_key == KEY
    monkeypatch.setenv("GATEWAY_KEY", KEY)
    with pytest.raises(HostedConfigError, match="not both"):
        HostedSettings.from_env()


def test_not_hosted_by_default(monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    assert HostedSettings.from_env().enabled is False


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [
        ("", 0),
        ("90", 90),
        ("30s", 30),
        ("2m", 120),
        ("720h", 2_592_000),
        ("1h30m", 5400),
        ("7d", 604800),
    ],
)
def test_durations(raw, seconds):
    assert parse_duration(raw, "X") == seconds


@pytest.mark.parametrize("raw", ["soon", "5 m", "1h-", "m5"])
def test_bad_durations(raw):
    with pytest.raises(HostedConfigError):
        parse_duration(raw, "X")


def test_idle_ttl_floor(monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "true")
    monkeypatch.setenv("GATEWAY_KEY", KEY)
    monkeypatch.setenv("SESSION_IDLE_TTL", "10m")
    with pytest.raises(HostedConfigError, match="1h"):
        HostedSettings.from_env()


def test_token_shape_and_session_id():
    assert valid_token_shape(TOKEN_A)
    assert not valid_token_shape("a" * 64)  # too few distinct characters
    assert not valid_token_shape("abc")
    assert not valid_token_shape("x" * 513)
    sid = session_id(TOKEN_A)
    assert len(sid) == 43 and TOKEN_A not in sid
    assert session_id(TOKEN_A) == sid  # stable across restarts


def test_record_round_trip():
    r = SessionRecord(created_at=1.0, last_used_at=2.0, paired_at=None)
    assert SessionRecord.from_bytes(r.to_bytes()) == r
    assert READY == "ready"


# --------------------------------------------------------------------------
# Lease margins, fencing, and the review's race findings
# --------------------------------------------------------------------------


@pytest.fixture
def fake_s3(monkeypatch):
    fake = FakeS3()

    async def _client():
        return fake

    monkeypatch.setattr(s3_session, "_get_client", _client)
    s3_session._manager._bucket = "bucket"
    return fake


async def test_recently_expired_lease_waits_out_clock_skew(tmp_path, fake_s3):
    # Expired one second ago by the holder's clock: within the skew margin.
    fake_s3.objects[LOCK_KEY] = json.dumps(
        {"owner": "other", "expires_at": time.time() - 1}
    ).encode()
    with pytest.raises(LockHeldError):
        await S3Store(tmp_path, 30).lock.try_acquire()


async def test_released_lease_is_taken_at_once(tmp_path, fake_s3):
    first = S3Store(tmp_path, 30).lock
    await first.try_acquire()
    await first.release()
    await S3Store(tmp_path, 30).lock.try_acquire()


async def test_renewal_failures_lose_the_lease_once_it_would_have_expired(
    tmp_path, fake_s3, monkeypatch
):
    lease = S3Store(tmp_path, 12).lock  # margin 2s, valid for 10s
    await lease.try_acquire()
    fake_s3.fail_puts = True
    assert await lease.renew() is True  # transient, still within validity

    real = time.monotonic
    monkeypatch.setattr("src.hosted.store.time.monotonic", lambda: real() + 11)
    assert await lease.renew() is False


async def test_a_hung_renewal_is_bounded(tmp_path, fake_s3):
    lease = S3Store(tmp_path, 12).lock
    await lease.try_acquire()

    async def hang(**_):
        await asyncio.sleep(60)

    fake_s3.put_object = hang
    t0 = time.monotonic()
    assert await lease.renew() is True  # timed out, still valid
    assert time.monotonic() - t0 < 3


async def test_after_losing_the_lock_nothing_is_stored(tmp_path, fake_s3):
    set_config(
        ServerConfig(
            server_mode=ServerMode.HTTP_AUTH,
            session_dir=str(tmp_path),
            s3_session_storage=True,
            s3_bucket="bucket",
        )
    )
    lost = []
    rt = Runtime(
        _settings(),
        S3Store(tmp_path, 30),
        session_dir=tmp_path,
        s3=True,
        on_lock_lost=lambda: lost.append(1),
    )
    await rt.start()
    await rt._lock_lost()
    temp = tmp_path / "pairing-x.session"
    temp.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        await rt.persist_pairing(SID_A, None, None, temp)
    assert f"{SID_A}.session" not in fake_s3.objects
    assert not rt.registry.is_paired(SID_A)
    await rt.stop()
    # A lost lease is not released: it belongs to the new owner.
    assert json.loads(fake_s3.objects[LOCK_KEY])["expires_at"] > 0
    set_config(None)


async def test_lock_wait_deadline_applies_to_storage_errors(backend):
    class Broken:
        renew_interval = None

        async def try_acquire(self):
            raise RuntimeError("storage down")

        async def release(self):
            pass

    rt = _runtime(backend, _settings(lock_wait_seconds=0.3))
    rt.store.lock = Broken()
    fatal = []
    rt._on_fatal = lambda: fatal.append(1)
    await rt.start()
    await asyncio.sleep(1.6)
    assert fatal == [1]
    await rt.stop()


async def test_touch_never_resurrects_a_forgotten_session(backend):
    rt = _runtime(backend, _settings(touch_interval_seconds=0))
    await rt.start()
    await rt.registry.ensure(SID_A)
    lock = rt.registry._lock
    # forget is queued on the registry lock ahead of a touch that already
    # read the record: the touch must not write it back afterwards.
    await lock.acquire()
    forget = asyncio.create_task(rt.registry.forget(SID_A))
    await asyncio.sleep(0)
    touch = asyncio.create_task(rt.registry.touch(SID_A))
    await asyncio.sleep(0)
    lock.release()
    await asyncio.gather(forget, touch)
    assert SID_A not in await rt.store.list_records()
    assert rt.registry.get(SID_A) is None
    await rt.stop()


async def test_close_logs_out_stored_data_even_without_a_paired_record(
    backend, monkeypatch
):
    rt = _runtime(backend)
    await rt.start()
    await rt.registry.ensure(SID_A)  # record says unpaired …
    path = backend.dir / f"{SID_A}.session"
    path.write_bytes(b"x")  # … but a session was stored
    logged_out = []

    async def fake_log_out(sid):
        logged_out.append(sid)
        return True

    monkeypatch.setattr("src.hosted.runtime._log_out", fake_log_out)
    assert await rt.close_session(SID_A) is True
    assert logged_out == [SID_A]
    assert not path.exists()
    await rt.stop()


async def test_one_failing_session_does_not_stop_the_sweep(backend, monkeypatch):
    rt = _runtime(backend, _settings(session_idle_ttl_seconds=3600))
    await rt.start()
    for sid in (SID_A, SID_B):
        await rt.registry.ensure(sid)
        rt.registry.get(sid).created_at = 0
    real_close = rt.close_session

    async def flaky(sid):
        if sid == SID_A:
            raise RuntimeError("s3 down")
        return await real_close(sid)

    monkeypatch.setattr(rt, "close_session", flaky)
    assert await rt.sweep() == 1
    assert rt.registry.get(SID_B) is None
    await rt.stop()


async def test_concurrent_pairing_starts_do_not_share_a_file(tmp_path):
    from src.hosted.pairing import PairingManager
    from tests.hosted.fakes import FakeTelethonClient

    async def ok(*_):
        return None

    mgr = PairingManager(
        session_dir=tmp_path,
        pairing_ttl=60,
        client_factory=lambda p: FakeTelethonClient(p),
        on_success=ok,
    )
    FakeTelethonClient.instances.clear()
    a, b = await asyncio.gather(mgr.start(SID_A), mgr.start(SID_A))
    assert a.temp_path != b.temp_path
    current = mgr.get(SID_A)
    assert current in (a, b)
    stale = a if current is b else b
    assert not stale.client.connected
    assert not stale.temp_path.exists()
    assert current.temp_path.exists()
    await mgr.cancel_all()
    assert not list(tmp_path.glob("pairing-*"))
