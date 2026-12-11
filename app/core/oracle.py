from __future__ import annotations

import fcntl
import hashlib
import hmac
import logging
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Optional

import oracledb

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)
_pools: dict[str, oracledb.ConnectionPool] = {}
_client_initialized = False
_lock = threading.Lock()
_last_attempt: dict[str, float] = {}
_last_error: dict[str, Optional[str]] = {}
_current: ContextVar[str] = ContextVar("oracle_connection", default="primary")
TCP_CONNECT_TIMEOUT = 5.0
# Network errors and a locked account (ORA-28000) are retried every minute:
# a logon on a locked account does not count as another failed logon.
RETRY_SECONDS = 60.0
# A wrong password (ORA-01017) is NOT retried. Every attempt counts toward the
# IFS lockout, and uvicorn runs several worker processes, so the first failure
# writes a marker that all workers share. Logons stay stopped until the
# password in .env changes (and the service restarts) or the marker is deleted.
BAD_LOGON_CODE = "ORA-01017"
GUARD_DIR = Path(os.environ.get("ORACLE_GUARD_DIR") or Path(__file__).resolve().parents[2] / "var" / "oracle-guard")


class OracleUnavailable(RuntimeError):
    pass


def use_connection(name: str):
    return _current.set(name)


def reset_connection(token) -> None:
    _current.reset(token)


def current_connection() -> str:
    return _current.get()


def connection_for_api_key(api_key: str, settings: Optional[Settings] = None) -> Optional[str]:
    """Return the Oracle connection for this key. An unknown key matches nothing."""
    settings = settings or get_settings()
    provided = (api_key or "").strip()
    if not provided:
        return None
    if _matches(provided, settings.api_key):
        return "primary"
    if settings.api_key_2.strip() and _matches(provided, settings.api_key_2):
        return "secondary"
    return None


def _matches(provided: str, expected: str) -> bool:
    expected = (expected or "").strip()
    if not expected:
        return False
    return hmac.compare_digest(provided.encode(), expected.encode())


def init_oracle_client(settings: Optional[Settings] = None) -> None:
    global _client_initialized
    if _client_initialized:
        return
    settings = settings or get_settings()
    oracledb.init_oracle_client(lib_dir=settings.oracle_client_lib_dir)
    _client_initialized = True
    logger.info("Oracle thick client initialized from %s", settings.oracle_client_lib_dir)


def create_pool(name: str = "primary", settings: Optional[Settings] = None) -> oracledb.ConnectionPool:
    settings = settings or get_settings()
    target = settings.connection(name)
    init_oracle_client(settings)
    dsn = oracledb.makedsn(
        str(target["host"]),
        int(target["port"]),
        service_name=str(target["service"]),
    )
    pool = oracledb.create_pool(
        user=str(target["user"]),
        password=str(target["password"]),
        dsn=dsn,
        min=int(target["pool_min"]),
        max=int(target["pool_max"]),
        increment=1,
        tcp_connect_timeout=TCP_CONNECT_TIMEOUT,
    )
    _pools[name] = pool
    logger.info(
        "Oracle pool ready name=%s host=%s service=%s user=%s read_only=%s",
        name,
        target["host"],
        target["service"],
        target["user"],
        target["read_only"],
    )
    return pool


def _fingerprint(target: dict) -> str:
    """Identifies one user/password/database combination without storing the password."""
    raw = "\0".join(str(target[k]) for k in ("user", "password", "host", "port", "service"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _marker_path(name: str) -> Path:
    return GUARD_DIR / f"{name}.bad-logon"


@contextmanager
def _logon_lock(name: str) -> Iterator[None]:
    """One logon attempt at a time across all worker processes."""
    GUARD_DIR.mkdir(parents=True, exist_ok=True)
    with open(GUARD_DIR / f"{name}.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _blocked_message(name: str) -> str:
    return (
        f"{BAD_LOGON_CODE} earlier with this password; logons to Oracle {name} are stopped so the "
        f"IFS account does not lock. Fix the password in .env and restart, or delete {_marker_path(name)}."
    )


def _bad_logon_blocked(name: str, fingerprint: str) -> bool:
    """True if this exact login already failed. A changed login clears the old marker."""
    marker = _marker_path(name)
    try:
        recorded = marker.read_text().strip()
    except FileNotFoundError:
        return False
    if recorded == fingerprint:
        return True
    marker.unlink(missing_ok=True)
    logger.info("Oracle %s login changed since the last %s; logons allowed again", name, BAD_LOGON_CODE)
    return False


def _record_bad_logon(name: str, fingerprint: str) -> None:
    marker = _marker_path(name)
    marker.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(fingerprint + "\n")


def try_create_pool(name: str = "primary", settings: Optional[Settings] = None) -> bool:
    """Create one pool if possible; never raises.

    A wrong password stops all further logons (see BAD_LOGON_CODE). Other errors,
    including a locked account, are retried at most every RETRY_SECONDS.
    """
    settings = settings or get_settings()
    if name == "secondary" and not settings.oracle2_enabled():
        return False
    with _lock:
        if name in _pools:
            return True
        fingerprint = _fingerprint(settings.connection(name))
        last_attempt = _last_attempt.get(name, 0.0)
        if last_attempt and time.monotonic() - last_attempt < RETRY_SECONDS:
            return False
        try:
            with _logon_lock(name):
                # Checked under the lock: another worker may have just failed.
                if _bad_logon_blocked(name, fingerprint):
                    _last_error[name] = _blocked_message(name)
                    return False
                _last_attempt[name] = time.monotonic()
                try:
                    create_pool(name, settings)
                    _last_error[name] = None
                    return True
                except Exception as exc:  # noqa: BLE001
                    message = str(exc).splitlines()[0][:300]
                    if BAD_LOGON_CODE in message:
                        _record_bad_logon(name, fingerprint)
                        _last_error[name] = f"{message} | {_blocked_message(name)}"
                        logger.error("Oracle pool %s: %s", name, _last_error[name])
                    else:
                        _last_error[name] = message
                        logger.error(
                            "Oracle pool %s unavailable (next retry in %ss): %s",
                            name,
                            int(RETRY_SECONDS),
                            message,
                        )
                    return False
        except OSError as exc:
            # The guard folder could not be used: do not risk a logon without it.
            _last_error[name] = f"Oracle logon guard unavailable ({exc}); not connecting"
            logger.error("Oracle pool %s: %s", name, _last_error[name])
            return False


def _drop_pool(name: str) -> None:
    """Forget this worker's pool so it opens no new connections."""
    with _lock:
        pool = _pools.pop(name, None)
    if pool is not None:
        try:
            pool.close()
        except Exception:  # noqa: BLE001  (busy connections: let them finish and be freed)
            pass


class GuardedPool:
    """A pool whose acquire() stops all logons after a wrong password.

    An open pool keeps working after the IFS password changes, but every new
    connection it opens (more traffic, a dropped connection) logs on with the
    old password. Without this, each worker would keep failing and lock the account.
    """

    def __init__(self, name: str, pool: oracledb.ConnectionPool, settings: Settings):
        self._name = name
        self._pool = pool
        self._settings = settings

    def acquire(self, *args, **kwargs):
        name = self._name
        fingerprint = _fingerprint(self._settings.connection(name))
        # Another worker may have hit the wrong password: stop here too.
        if _marker_path(name).exists() and _bad_logon_blocked(name, fingerprint):
            _drop_pool(name)
            _last_error[name] = _blocked_message(name)
            raise OracleUnavailable(f"Oracle {name} unavailable: {_last_error[name]}")
        try:
            return self._pool.acquire(*args, **kwargs)
        except Exception as exc:
            message = str(exc).splitlines()[0][:300]
            if BAD_LOGON_CODE not in message:
                raise
            try:
                _record_bad_logon(name, fingerprint)
            except OSError as marker_exc:
                logger.error("Oracle %s: could not write the logon guard marker: %s", name, marker_exc)
            _drop_pool(name)
            _last_error[name] = f"{message} | {_blocked_message(name)}"
            logger.error("Oracle pool %s: %s", name, _last_error[name])
            raise OracleUnavailable(f"Oracle {name} unavailable: {_last_error[name]}") from exc

    def __getattr__(self, item):
        return getattr(self._pool, item)


def get_pool() -> GuardedPool:
    name = _current.get()
    settings = get_settings()
    if name == "secondary" and not settings.oracle2_enabled():
        raise OracleUnavailable("Second Oracle connection is not configured")
    pool = _pools.get(name)
    if pool is None and not try_create_pool(name, settings):
        raise OracleUnavailable(
            f"Oracle {name} unavailable: {_last_error.get(name) or 'pool not initialized'}"
        )
    try:
        return GuardedPool(name, _pools[name], settings)
    except KeyError:
        # Dropped by another thread after a wrong password.
        raise OracleUnavailable(
            f"Oracle {name} unavailable: {_last_error.get(name) or 'pool closed'}"
        ) from None


def current_read_only() -> bool:
    return bool(get_settings().connection(_current.get())["read_only"])


def current_service() -> str:
    return str(get_settings().connection(_current.get())["service"])


def close_pool() -> None:
    for name, pool in list(_pools.items()):
        pool.close()
        _pools.pop(name, None)
