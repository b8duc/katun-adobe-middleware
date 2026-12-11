from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

import oracledb

from app.core.oracle import get_pool

MEXICO_FUNC = "KTNA.KTNA_PRICE_LIST_UPDATE.Get_Mexico_Currency_Rate"
STANDARD_FUNC = "KATUNAPP.CURRENCY_RATE_API.Get_Currency_Rate"
RATE_TABLE = "KATUNAPP.CURRENCY_RATE_TAB"
DEFAULT_COMPANY = "100"
MEXICO_CURRENCY = "MXN"


def _format_rate(value: Any) -> Optional[str]:
    if value is None:
        return None
    quantized = Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if quantized <= 0:
        return None
    return format(quantized, "f")


def _as_oracle_date(rate_date: date) -> datetime:
    return datetime(rate_date.year, rate_date.month, rate_date.day)


def _call_plsql(sql: str, binds: dict[str, Any]) -> Any:
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            rate_var = cur.var(oracledb.NUMBER)
            params = dict(binds)
            params["rate"] = rate_var
            cur.execute(sql, params)
            return rate_var.getvalue()


def _lookup_table_rate(company: str, currency_code: str, currency_type: str, rate_date: date) -> Any:
    sql = f"""
        SELECT currency_rate FROM (
            SELECT currency_rate
            FROM {RATE_TABLE}
            WHERE company = :company
              AND currency_code = :currency_code
              AND currency_type = :currency_type
              AND valid_from <= :rate_date
            ORDER BY valid_from DESC
        )
        WHERE ROWNUM = 1
    """
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                company=company,
                currency_code=currency_code,
                currency_type=str(currency_type),
                rate_date=_as_oracle_date(rate_date),
            )
            row = cur.fetchone()
            return row[0] if row else None


def get_mexico_rate(rate_date: date) -> Optional[str]:
    value = None
    try:
        value = _call_plsql(
            f"""
            BEGIN
                :rate := {MEXICO_FUNC}(:rate_date);
            END;
            """,
            {"rate_date": _as_oracle_date(rate_date)},
        )
    except oracledb.DatabaseError:
        value = None

    if value is None:
        value = _lookup_table_rate(DEFAULT_COMPANY, MEXICO_CURRENCY, "1", rate_date)
    if value is None:
        value = _lookup_table_rate(DEFAULT_COMPANY, MEXICO_CURRENCY, "2", rate_date)

    return _format_rate(value)


def get_currency_rate(
    site_id: str,
    currency_code: str,
    currency_type: int,
    rate_date: date,
) -> Optional[str]:
    company = (site_id or "").strip() or DEFAULT_COMPANY
    currency_code = currency_code.strip().upper()
    type_code = str(currency_type)
    binds = {
        "company": company,
        "currency_code": currency_code,
        "currency_type": type_code,
        "rate_date": _as_oracle_date(rate_date),
    }

    value = None
    try:
        value = _call_plsql(
            f"""
            BEGIN
                :rate := {STANDARD_FUNC}(:company, :currency_code, :currency_type, :rate_date);
            END;
            """,
            binds,
        )
    except oracledb.DatabaseError:
        try:
            conv = None
            pool = get_pool()
            with pool.acquire() as conn:
                with conn.cursor() as cur:
                    conv_var = cur.var(oracledb.NUMBER)
                    rate_var = cur.var(oracledb.NUMBER)
                    cur.execute(
                        f"""
                        BEGIN
                            {STANDARD_FUNC}(:conv, :rate, :company, :currency_code, :currency_type, :rate_date);
                        END;
                        """,
                        {
                            "conv": conv_var,
                            "rate": rate_var,
                            **binds,
                        },
                    )
                    value = rate_var.getvalue()
                    conv = conv_var.getvalue()
            _ = conv
        except oracledb.DatabaseError:
            value = None

    if value is None:
        value = _lookup_table_rate(company, currency_code, type_code, rate_date)
    if value is None and company != DEFAULT_COMPANY:
        value = _lookup_table_rate(DEFAULT_COMPANY, currency_code, type_code, rate_date)

    return _format_rate(value)
