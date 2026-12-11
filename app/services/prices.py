from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Optional

import oracledb

from app.core.config import get_settings
from app.core.oracle import current_connection, current_read_only, get_pool

logger = logging.getLogger(__name__)

REFRESH_PROC = "KOLC.KOLC_IFS_CUSTOMER_PKG.Refresh_Cust_Prod_Offering_PRC"
_refresh_lock = threading.Lock()
_refresh_last: dict[str, float] = {}
_refresh_wait: dict[str, threading.Event] = {}

CALL_FOR_PRICE = 999999999

_PRICE_SELECT = """
SELECT CUST_ID, SITE_ID, PART_ID, CURRENCY_CODE, PRICE_LIST,
       CASE WHEN REGULAR_PRICE = :cfp THEN 'call_for_price'
            ELSE TO_CHAR(REGULAR_PRICE) END AS REGULAR_PRICE,
       CASE WHEN FINAL_PRICE = :cfp THEN 'call_for_price'
            ELSE TO_CHAR(FINAL_PRICE) END AS FINAL_PRICE,
       CREATION_DATE
FROM   {table}
"""


def _serialize(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ", timespec="seconds")
    return value


def _row_to_magento(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "PART_ID": row.get("PART_ID"),
        "CUST_ID": row.get("CUST_ID"),
        "SITE_ID": row.get("SITE_ID"),
        "REGULAR_PRICE": row.get("REGULAR_PRICE"),
        "FINAL_PRICE": row.get("FINAL_PRICE"),
        "PRICE_LIST": row.get("PRICE_LIST"),
        "CURRENCY_CODE": row.get("CURRENCY_CODE"),
        "CREATION_DATE": row.get("CREATION_DATE"),
    }


def _fetch(sql: str, binds: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, binds or {})
            headers = [d[0] for d in cur.description]
            return [{h: _serialize(v) for h, v in zip(headers, raw)} for raw in cur]


def ping_oracle() -> dict[str, Any]:
    rows = _fetch(
        "select sys_context('userenv','service_name') as service_name, "
        "sys_context('userenv','db_name') as db_name, user as db_user from dual"
    )
    return rows[0] if rows else {}


def get_table_stats() -> dict[str, Any]:
    settings = get_settings()
    rows = _fetch(
        f"""
        select
            count(*) as row_count,
            count(distinct CUST_ID) as customer_count,
            count(distinct PART_ID) as catalog_count,
            count(distinct SITE_ID) as site_count,
            max(CREATION_DATE) as max_creation_date
        from {settings.price_table}
        """
    )
    return rows[0] if rows else {}


def lookup_prices(
    catalog_nos: Iterable[str],
    cust_id: str,
    site_id: Optional[str] = None,
    price_list: Optional[str] = None,
) -> list[dict[str, Any]]:
    settings = get_settings()
    catalogs = [c.strip() for c in catalog_nos if c and str(c).strip()]
    cust_id = (cust_id or "").strip()
    if not catalogs or not cust_id:
        return []

    _refresh_offering(cust_id, site_id)

    binds: dict[str, Any] = {"cfp": CALL_FOR_PRICE, "cust_id": cust_id}
    placeholders = []
    for i, catalog in enumerate(catalogs):
        key = f"p{i}"
        binds[key] = catalog
        placeholders.append(f":{key}")

    filters = ["CUST_ID = :cust_id", f"PART_ID IN ({', '.join(placeholders)})"]
    if site_id:
        binds["site_id"] = str(site_id)
        filters.append("SITE_ID = :site_id")
    if price_list:
        binds["price_list"] = price_list
        filters.append("PRICE_LIST = :price_list")

    sql = _PRICE_SELECT.format(table=settings.price_table) + " WHERE " + " AND ".join(filters)
    sql += " ORDER BY PART_ID, PRICE_LIST"
    rows = _fetch(sql, binds)
    return [{**row, "magento": _row_to_magento(row)} for row in rows]




def _refresh_offering(cust_id: str, site_id: Optional[str]) -> None:
    """Rebuild KOLC_CUST_PRODUCT_OFFERING for this customer + site, then SELECT.

    Dicky: refresh before the price query. Used by GET /prices (PLP) and
    GET /prices/all offset=0 (login). Same customer+site is throttled (default 15 min).
    Concurrent callers wait for the in-flight refresh instead of starting a second one.
    Failures are logged; the SELECT still runs.
    """
    settings = get_settings()
    if current_read_only():
        return
    site = (str(site_id).strip() if site_id is not None else "")
    if not site or site == "0":
        logger.warning("Skip %s: site_id is required (cust_id=%s)", REFRESH_PROC, cust_id)
        return

    throttle = int(getattr(settings, "price_refresh_throttle_seconds", 900) or 0)
    key = f"{current_connection()}|{cust_id}|{site}"
    now = time.monotonic()
    wait_for: Optional[threading.Event] = None
    with _refresh_lock:
        inflight = _refresh_wait.get(key)
        if inflight is not None:
            wait_for = inflight
        else:
            last = _refresh_last.get(key, 0.0)
            if throttle > 0 and now - last < throttle:
                logger.info(
                    "Skip %s for %s: throttled (%.0fs left)",
                    REFRESH_PROC,
                    key,
                    throttle - (now - last),
                )
                return
            wait_for = threading.Event()
            _refresh_wait[key] = wait_for
            inflight = None

    if inflight is not None:
        wait_for.wait(timeout=30)
        return

    t0 = time.perf_counter()
    try:
        pool = get_pool()
        with pool.acquire() as conn:
            with conn.cursor() as cur:
                flag = cur.var(oracledb.STRING)
                refreshed_at = cur.var(oracledb.DATETIME)
                cur.callproc(REFRESH_PROC, [cust_id, site, flag, refreshed_at])
                conn.commit()
                flag_val = flag.getvalue()
                date_val = refreshed_at.getvalue()
        elapsed_ms = (time.perf_counter() - t0) * 1000
        with _refresh_lock:
            _refresh_last[key] = time.monotonic()
        logger.info(
            "%s cust_id=%s site_id=%s flag=%s date=%s in %.0fms",
            REFRESH_PROC,
            cust_id,
            site,
            flag_val,
            date_val,
            elapsed_ms,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "%s failed for cust_id=%s site_id=%s: %s",
            REFRESH_PROC,
            cust_id,
            site,
            str(exc).splitlines()[0][:300],
        )
    finally:
        with _refresh_lock:
            _refresh_wait.pop(key, None)
        wait_for.set()


def lookup_all_prices(
    cust_id: str,
    site_id: Optional[str] = None,
    price_list: Optional[str] = None,
    limit: int = 5000,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Refresh offering on the first page, then SELECT one page."""
    settings = get_settings()
    cust_id = (cust_id or "").strip()
    if not cust_id:
        return []
    limit = max(1, min(int(limit or 5000), 5000))
    offset = max(0, int(offset or 0))
    if offset == 0:
        _refresh_offering(cust_id, site_id)

    binds: dict[str, Any] = {
        "cfp": CALL_FOR_PRICE,
        "cust_id": cust_id,
        "row_offset": offset,
    }
    filters = ["CUST_ID = :cust_id"]
    if site_id:
        binds["site_id"] = str(site_id)
        filters.append("SITE_ID = :site_id")
    if price_list:
        binds["price_list"] = price_list
        filters.append("PRICE_LIST = :price_list")

    binds["row_end"] = offset + limit
    sql = f"""
        select * from (
            select page_q.*, rownum as rn_ from (
                {_PRICE_SELECT.format(table=settings.price_table)}
                WHERE {" AND ".join(filters)}
                order by PART_ID, PRICE_LIST, SITE_ID, CURRENCY_CODE, CREATION_DATE
            ) page_q
            where rownum <= :row_end
        ) where rn_ > :row_offset
    """
    rows = _fetch(sql, binds)
    for row in rows:
        row.pop("RN_", None)
        row.pop("rn_", None)
    return [{**row, "magento": _row_to_magento(row)} for row in rows]

def get_delta(
    since: datetime,
    cust_id: str,
    site_id: Optional[str] = None,
    price_list: Optional[str] = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    settings = get_settings()
    cust_id = (cust_id or "").strip()
    if not cust_id:
        return []

    binds: dict[str, Any] = {
        "cfp": CALL_FOR_PRICE,
        "since": since,
        "cust_id": cust_id,
        "row_limit": limit,
    }
    filters = ["CUST_ID = :cust_id", "CREATION_DATE >= :since"]
    if site_id:
        binds["site_id"] = str(site_id)
        filters.append("SITE_ID = :site_id")
    if price_list:
        binds["price_list"] = price_list
        filters.append("PRICE_LIST = :price_list")

    sql = f"""
        select * from (
            {_PRICE_SELECT.format(table=settings.price_table)}
            WHERE {' AND '.join(filters)}
            order by CREATION_DATE asc, PART_ID, PRICE_LIST
        ) where rownum <= :row_limit
    """
    rows = _fetch(sql, binds)
    return [{**row, "magento": _row_to_magento(row)} for row in rows]
