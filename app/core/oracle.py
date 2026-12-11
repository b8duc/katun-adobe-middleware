from __future__ import annotations

import hmac
import logging
import threading
import time
from contextvars import ContextVar
from typing import Optional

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
# Each failed attempt is a failed logon on the IFS account; keep retries sparse
# so a wrong password cannot lock it (ORA-28000).
RETRY_SECONDS = 60.0
RETRY_SECONDS_BAD_LOGON = 300.0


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


def try_create_pool(name: str = "primary", settings: Optional[Settings] = None) -> bool:
    """Create one pool if possible; never raises. Respects the retry backoff."""
    settings = settings or get_settings()
    if name == "secondary" and not settings.oracle2_enabled():
        return False
    with _lock:
        if name in _pools:
            return True
        last_error = _last_error.get(name)
        wait = RETRY_SECONDS_BAD_LOGON if last_error and "ORA-01017" in last_error else RETRY_SECONDS
        last_attempt = _last_attempt.get(name, 0.0)
        if last_attempt and time.monotonic() - last_attempt < wait:
            return False
        _last_attempt[name] = time.monotonic()
        try:
            create_pool(name, settings)
            _last_error[name] = None
            return True
        except Exception as exc:  # noqa: BLE001
            message = str(exc).splitlines()[0][:300]
            _last_error[name] = message
            logger.error(
                "Oracle pool %s unavailable (next retry in %ss): %s",
                name,
                int(RETRY_SECONDS_BAD_LOGON if "ORA-01017" in message else RETRY_SECONDS),
                message,
            )
            return False


def get_pool() -> oracledb.ConnectionPool:
    name = _current.get()
    settings = get_settings()
    if name == "secondary" and not settings.oracle2_enabled():
        raise OracleUnavailable("Second Oracle connection is not configured")
    pool = _pools.get(name)
    if pool is None and not try_create_pool(name, settings):
        raise OracleUnavailable(
            f"Oracle {name} unavailable: {_last_error.get(name) or 'pool not initialized'}"
        )
    return _pools[name]


def current_read_only() -> bool:
    return bool(get_settings().connection(_current.get())["read_only"])


def current_service() -> str:
    return str(get_settings().connection(_current.get())["service"])


def close_pool() -> None:
    for name, pool in list(_pools.items()):
        pool.close()
        _pools.pop(name, None)
