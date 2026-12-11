"""The wrong-password guard: one failed logon at most per password, across workers."""
import multiprocessing as mp
import os

import pytest

from app.core import oracle
from app.core.config import Settings

BAD = "ORA-01017: invalid credential or not authorized; logon denied"
LOCKED = "ORA-28000: The account is locked."


def make_settings(password="secret"):
    return Settings(_env_file=None, api_key="k", oracle_user="adobemw", oracle_password=password,
                    oracle_host="10.0.0.1", oracle_service="IFS1G")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(oracle, "GUARD_DIR", tmp_path / "guard")
    oracle._pools.clear()
    oracle._last_attempt.clear()
    oracle._last_error.clear()
    yield
    oracle._pools.clear()


def fail_with(message, calls):
    def create_pool(name, settings):
        calls.append(name)
        raise RuntimeError(message)
    return create_pool


def test_wrong_password_is_tried_once_then_stopped(monkeypatch):
    calls = []
    monkeypatch.setattr(oracle, "create_pool", fail_with(BAD, calls))
    s = make_settings()
    assert oracle.try_create_pool("primary", s) is False
    # Even with the retry timer long expired, no new logon.
    oracle._last_attempt.clear()
    assert oracle.try_create_pool("primary", s) is False
    assert calls == ["primary"]
    assert "logons to Oracle primary are stopped" in oracle._last_error["primary"]
    assert oct(os.stat(oracle._marker_path("primary")).st_mode & 0o777) == "0o600"


def test_marker_holds_no_password(monkeypatch):
    monkeypatch.setattr(oracle, "create_pool", fail_with(BAD, []))
    oracle.try_create_pool("primary", make_settings("TopSecret#1"))
    assert "TopSecret" not in oracle._marker_path("primary").read_text()


def test_new_password_allows_logon_again(monkeypatch):
    monkeypatch.setattr(oracle, "create_pool", fail_with(BAD, []))
    oracle.try_create_pool("primary", make_settings("old"))
    assert oracle._marker_path("primary").exists()

    oracle._last_attempt.clear()
    created = []
    monkeypatch.setattr(oracle, "create_pool", lambda name, s: created.append(name) or oracle._pools.setdefault(name, object()))
    assert oracle.try_create_pool("primary", make_settings("new")) is True
    assert created == ["primary"]
    assert not oracle._marker_path("primary").exists()


def test_deleting_marker_allows_logon_again(monkeypatch):
    calls = []
    monkeypatch.setattr(oracle, "create_pool", fail_with(BAD, calls))
    s = make_settings()
    oracle.try_create_pool("primary", s)
    oracle._marker_path("primary").unlink()
    oracle._last_attempt.clear()
    oracle.try_create_pool("primary", s)
    assert calls == ["primary", "primary"]


def test_locked_account_still_retried_after_backoff(monkeypatch):
    calls = []
    monkeypatch.setattr(oracle, "create_pool", fail_with(LOCKED, calls))
    s = make_settings()
    assert oracle.try_create_pool("primary", s) is False
    assert oracle.try_create_pool("primary", s) is False  # inside backoff: no attempt
    oracle._last_attempt.clear()                         # backoff over
    assert oracle.try_create_pool("primary", s) is False
    assert calls == ["primary", "primary"]
    assert not oracle._marker_path("primary").exists()


def test_get_pool_reports_why(monkeypatch):
    monkeypatch.setattr(oracle, "create_pool", fail_with(BAD, []))
    monkeypatch.setattr(oracle, "get_settings", make_settings)
    with pytest.raises(oracle.OracleUnavailable, match="are stopped"):
        oracle.get_pool()


def test_unusable_guard_dir_means_no_logon(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(oracle, "GUARD_DIR", blocker / "guard")  # parent is a file
    calls = []
    monkeypatch.setattr(oracle, "create_pool", fail_with(BAD, calls))
    assert oracle.try_create_pool("primary", make_settings()) is False
    assert calls == []
    assert "guard unavailable" in oracle._last_error["primary"]


def _worker(guard_dir, attempts_file, start):
    from app.core import oracle as o

    o.GUARD_DIR = guard_dir

    def create_pool(name, settings):
        with open(attempts_file, "a") as fh:
            fh.write("x\n")
        raise RuntimeError(BAD)

    o.create_pool = create_pool
    start.wait()
    o.try_create_pool("primary", make_settings())


def test_four_workers_starting_together_make_one_logon(tmp_path):
    ctx = mp.get_context("spawn")
    start = ctx.Event()
    attempts = tmp_path / "attempts"
    procs = [ctx.Process(target=_worker, args=(tmp_path / "guard", str(attempts), start)) for _ in range(4)]
    for p in procs:
        p.start()
    start.set()
    for p in procs:
        p.join(30)
        assert p.exitcode == 0
    assert attempts.read_text().count("x") == 1


# --- An open pool whose password changed underneath it -------------------------------------

class FakePool:
    def __init__(self, error=None):
        self.error = error
        self.acquired = 0
        self.closed = False
        self.max = 4

    def acquire(self):
        self.acquired += 1
        if self.error:
            raise RuntimeError(self.error)
        return "conn"

    def close(self):
        self.closed = True


@pytest.fixture
def open_pool(monkeypatch):
    def make(error=None):
        pool = FakePool(error)
        oracle._pools["primary"] = pool
        monkeypatch.setattr(oracle, "get_settings", make_settings)
        return pool
    return make


def test_open_pool_works_normally(open_pool):
    pool = open_pool()
    guarded = oracle.get_pool()
    assert guarded.acquire() == "conn"
    assert guarded.max == 4  # other pool attributes pass through


def test_wrong_password_on_new_connection_stops_and_drops_pool(open_pool, monkeypatch):
    pool = open_pool(BAD)
    with pytest.raises(oracle.OracleUnavailable, match="are stopped"):
        oracle.get_pool().acquire()
    assert pool.closed and "primary" not in oracle._pools
    assert oracle._marker_path("primary").exists()

    # The next request must not log on again, even after the retry timer.
    calls = []
    monkeypatch.setattr(oracle, "create_pool", fail_with(BAD, calls))
    oracle._last_attempt.clear()
    with pytest.raises(oracle.OracleUnavailable, match="are stopped"):
        oracle.get_pool()
    assert calls == [] and pool.acquired == 1


def test_other_errors_on_acquire_pass_through(open_pool):
    pool = open_pool("DPY-4011: the database or network closed the connection")
    with pytest.raises(RuntimeError, match="DPY-4011"):
        oracle.get_pool().acquire()
    assert not pool.closed and "primary" in oracle._pools
    assert not oracle._marker_path("primary").exists()


def test_marker_from_another_worker_stops_this_pool_before_any_logon(open_pool):
    pool = open_pool()
    guarded = oracle.get_pool()
    # Another worker records the wrong password for the same login.
    oracle.GUARD_DIR.mkdir(parents=True, exist_ok=True)
    oracle._record_bad_logon("primary", oracle._fingerprint(make_settings().connection("primary")))
    with pytest.raises(oracle.OracleUnavailable, match="are stopped"):
        guarded.acquire()
    assert pool.acquired == 0 and pool.closed


def test_marker_for_an_old_password_does_not_stop_open_pool(open_pool):
    pool = open_pool()
    oracle.GUARD_DIR.mkdir(parents=True, exist_ok=True)
    oracle._record_bad_logon("primary", oracle._fingerprint(make_settings("old").connection("primary")))
    assert oracle.get_pool().acquire() == "conn"
    assert not oracle._marker_path("primary").exists()
