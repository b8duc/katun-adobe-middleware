from __future__ import annotations

from typing import Any, Optional

from app.core.oracle import get_pool

TABLE = "KOLC.KOLC_STORE_FRONT_CONFIGS"


def list_configs(store_front_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Read KOLC.KOLC_STORE_FRONT_CONFIGS for Magento one-shot sync."""
    sql = f"""
        SELECT STORE_FRONT_ID, CONFIG_CODE, CONFIG_VALUE
        FROM {TABLE}
    """
    binds: dict[str, Any] = {}
    if store_front_id is not None and store_front_id.strip() != "":
        sql += " WHERE STORE_FRONT_ID = :store_front_id"
        binds["store_front_id"] = store_front_id.strip()
    sql += " ORDER BY STORE_FRONT_ID, CONFIG_CODE"

    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, binds)
            rows = []
            for store_front, code, value in cur.fetchall():
                rows.append(
                    {
                        "STORE_FRONT_ID": int(store_front) if store_front is not None else None,
                        "CONFIG_CODE": str(code or ""),
                        "CONFIG_VALUE": None if value is None else str(value),
                    }
                )
            return rows
