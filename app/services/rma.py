from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import oracledb

from app.core.oracle import current_connection, get_pool

PKG = "KOLC.KOLC_RETURN_MATERIALS_PKG"
USER_PKG = "KOLC.KOLC_USER_PKG"
HEADER_TABLE = "KOLC.KOLC_RETURN_MATERIALS"
LINE_TABLE = "KOLC.KOLC_RETURN_MATERIAL_LINES"
REASON_TABLE = "KOLC.KOLC_RETURN_MATERIAL_REASON"
DOCS_TABLE = "KOLC.KOLC_RETURN_MATERIAL_DOCS"
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "pdf", "docx", "xlsx", "png"}
MAX_FILE_BYTES = 15 * 1024 * 1024


def _serialize(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _rows_from_ref(ref) -> list[dict[str, Any]]:
    if ref is None:
        return []
    headers = [d[0] for d in (ref.description or [])]
    return [{h: _serialize(v) for h, v in zip(headers, raw)} for raw in ref]


def _call_cursor(name: str, params: list[Any]) -> list[dict[str, Any]]:
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            try:
                ref = cur.callfunc(name, oracledb.CURSOR, params)
                return _rows_from_ref(ref)
            except oracledb.DatabaseError:
                out = cur.var(oracledb.CURSOR)
                cur.callproc(name, list(params) + [out])
                return _rows_from_ref(out.getvalue())


def _table_columns(table: str) -> dict[str, tuple[str, int, bool]]:
    return _table_columns_for(current_connection(), table)


@lru_cache(maxsize=16)
def _table_columns_for(_connection: str, table: str) -> dict[str, tuple[str, int, bool]]:
    owner, name = table.split(".", 1)
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT column_name, data_type, char_length, nullable
                FROM all_tab_columns
                WHERE owner = :owner AND table_name = :name
                """,
                owner=owner.upper(),
                name=name.upper(),
            )
            return {
                str(row[0]).upper(): (str(row[1]).upper(), int(row[2] or 0), row[3] == "Y")
                for row in cur.fetchall()
            }


def _fit(value: Any, data_type: str, max_chars: int) -> Any:
    if isinstance(value, str):
        value = value.strip()
        if value == "":
            return None
        if "CHAR" in data_type and max_chars > 0:
            return value[:max_chars]
    return value


def _insert_row(cur, table: str, data: dict[str, Any]) -> None:
    columns_meta = _table_columns(table)
    payload = {}
    for key, value in data.items():
        meta = columns_meta.get(key.upper())
        if meta is None:
            continue
        data_type, max_chars, nullable = meta
        value = _fit(value, data_type, max_chars)
        if value is None and not nullable:
            raise ValueError(f"{key} is required")
        payload[key] = value
    if not payload:
        raise RuntimeError(f"No matching columns for insert into {table}")
    columns = ", ".join(payload.keys())
    binds = ", ".join(f":{key}" for key in payload)
    cur.execute(f"INSERT INTO {table} ({columns}) VALUES ({binds})", payload)


def _next_return_material_id(cur) -> int:
    cur.execute("SELECT KOLC.KOLC_RETURN_MATERIALS_S1.NEXTVAL FROM dual")
    return int(cur.fetchone()[0])


def get_history(cust_id: str, lang_code: str, store_front: str) -> list[dict[str, Any]]:
    rows = _call_cursor(
        f"{PKG}.get_cust_rma_history_summary",
        [cust_id, lang_code, store_front],
    )
    seen = {str(row.get("RM_NO") or "") for row in rows}
    for extra in _local_history(cust_id):
        key = str(extra.get("RM_NO") or "")
        if key and key not in seen:
            rows.insert(0, extra)
            seen.add(key)
    return rows


def _local_history(cust_id: str) -> list[dict[str, Any]]:
    """KOLC headers with an IFS RMA number, used when IFS history lags."""
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT RETURN_MATERIAL_ID, IFS_RMA_NUM, RETURN_TYPE, STATUS, CUST_REF_NUM,
                       CREATION_DATE
                FROM {HEADER_TABLE}
                WHERE CUST_ID = :cust_id
                  AND NVL(IFS_RMA_NUM, 0) > 0
                ORDER BY RETURN_MATERIAL_ID DESC
                """,
                cust_id=cust_id,
            )
            headers = [d[0] for d in cur.description]
            out = []
            for raw in cur:
                row = {h: _serialize(v) for h, v in zip(headers, raw)}
                out.append({
                    "RM_NO": row.get("IFS_RMA_NUM"),
                    "CUSTOMER_ID": cust_id,
                    "RETURN_TYPE": row.get("RETURN_TYPE"),
                    "CUSTOMER_REFERENCE_NBR": row.get("CUST_REF_NUM"),
                    "RM_DATE": row.get("CREATION_DATE"),
                    "RM_AMOUNT": None,
                    "CURRENCY_CODE": None,
                    "EXTERNAL_STATUS": row.get("STATUS"),
                    "INTERNAL_STATUS": row.get("STATUS"),
                    "STATUS": row.get("STATUS"),
                })
            return out


def get_returned_orders(cust_id: str) -> list[dict[str, Any]]:
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT l.IFS_ORDER_NUM, l.IFS_INVOICE_NO, l.PART_ID
                FROM {LINE_TABLE} l
                JOIN {HEADER_TABLE} h ON h.RETURN_MATERIAL_ID = l.RETURN_MATERIAL_ID
                WHERE h.CUST_ID = :cust_id
                  AND NVL(h.IFS_RMA_NUM, 0) > 0
                  AND l.IFS_ORDER_NUM IS NOT NULL
                """,
                cust_id=cust_id,
            )
            headers = [d[0] for d in cur.description]
            return [{h: _serialize(v) for h, v in zip(headers, raw)} for raw in cur]


def get_detail(rma_num: str, lang_code: str) -> list[dict[str, Any]]:
    rows = _call_cursor(
        f"{PKG}.get_rma_item_history_fnc",
        [rma_num, lang_code],
    )
    if rows:
        return rows
    return _submitted_lines(rma_num)


def _submitted_lines(rma_num: str) -> list[dict[str, Any]]:
    """Lines saved on create, used when IFS item history has no rows yet."""
    try:
        rma_id = int(str(rma_num).strip())
    except ValueError:
        return []
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT h.STATUS,
                       l.RETURN_MATERIAL_LINE_ID,
                       l.PART_ID,
                       l.PART_DESCR,
                       l.QTY_TO_RETURN,
                       l.IFS_ORDER_NUM,
                       l.IFS_ORDER_LINE_NO,
                       l.IFS_INVOICE_NO,
                       l.IFS_INVOICE_ITEM_ID,
                       l.RETURN_REASON,
                       l.SERIAL_LOT_NUM
                FROM {LINE_TABLE} l
                JOIN {HEADER_TABLE} h
                  ON h.RETURN_MATERIAL_ID = l.RETURN_MATERIAL_ID
                WHERE h.IFS_RMA_NUM = :rma_num
                   OR (
                        h.RETURN_MATERIAL_ID = :rma_num
                        AND NOT EXISTS (
                            SELECT 1
                            FROM {HEADER_TABLE} match_ifs
                            WHERE match_ifs.IFS_RMA_NUM = :rma_num
                        )
                   )
                ORDER BY l.RETURN_MATERIAL_LINE_ID
                """,
                rma_num=rma_id,
            )
            headers = [d[0] for d in cur.description]
            stored = [{name: _serialize(value) for name, value in zip(headers, raw)} for raw in cur]
    return [_as_detail_line(row) for row in stored]


def _as_detail_line(row: dict[str, Any]) -> dict[str, Any]:
    part = row.get("PART_ID")
    invoice = row.get("IFS_INVOICE_NO")
    order_line = row.get("IFS_ORDER_LINE_NO")
    invoice_line = row.get("IFS_INVOICE_ITEM_ID")
    status = row.get("STATUS")
    if isinstance(status, str) and status.strip().upper() == "SUBMITTED":
        status = "pending"
    line_no = invoice_line if invoice_line not in (None, "") else order_line
    return {
        "PART_ID": part,
        "PART_NUM": part,
        "PART_DESCR": row.get("PART_DESCR"),
        "QTY_TO_RETURN": row.get("QTY_TO_RETURN"),
        "INVOICE_NUM": invoice,
        "IFS_INVOICE_NO": invoice,
        "INV_LINE_NO": line_no,
        "ORD_LINE_NO": order_line,
        "IFS_ORDER_LINE_NO": order_line,
        "ORDER_NUM": row.get("IFS_ORDER_NUM"),
        "RETURN_REASON": row.get("RETURN_REASON"),
        "SERIAL_LOT_NUM": row.get("SERIAL_LOT_NUM"),
        "EXTERNAL_STATUS": status,
        "LINE_ITEM_STATUS": status,
        "RETURN_MATERIAL_LINE_ID": row.get("RETURN_MATERIAL_LINE_ID"),
    }


def get_eligible_orders(
    cust_id: str,
    part_id: str,
    return_type: str,
    store_front: str,
) -> list[dict[str, Any]]:
    """IFS QTY_AVAIL_TO_RETURN already subtracts earlier RMAs. Same order can be returned again."""
    return _call_cursor(
        f"{PKG}.get_order_drop_down_list",
        [cust_id, part_id, return_type, store_front],
    )


def get_reasons(store_front_id: str) -> list[dict[str, Any]]:
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT STORE_FRONT_ID, RETURN_REASON_CODE, RETURN_REASON_DESCRIPTION, RESTOCKING_FEE
                FROM {REASON_TABLE}
                WHERE STORE_FRONT_ID = :store_front_id
                ORDER BY RETURN_REASON_CODE
                """,
                store_front_id=store_front_id,
            )
            headers = [d[0] for d in cur.description]
            return [{h: _serialize(v) for h, v in zip(headers, raw)} for raw in cur]


def is_upload_cap_reached(user_id: int, current_uploads: int, max_uploads: int) -> bool:
    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            reached = cur.var(oracledb.DB_TYPE_VARCHAR, 8)
            cur.execute(
                f"""
                BEGIN
                    :reached := {USER_PKG}.is_maximum_upload_reached_fnc(
                        :user_id, :current_uploads, :max_uploads
                    );
                END;
                """,
                user_id=user_id,
                current_uploads=current_uploads,
                max_uploads=max_uploads,
                reached=reached,
            )
            value = reached.getvalue()
    if isinstance(value, str):
        return value.strip().upper() in {"Y", "YES", "TRUE", "1"}
    return bool(value)


def create_rma(payload: dict[str, Any]) -> dict[str, Any]:
    header = payload.get("header") or {}
    lines = payload.get("lines") or []
    if not isinstance(header, dict) or not isinstance(lines, list) or lines == []:
        raise ValueError("header and lines are required")

    return_type = str(header.get("RETURN_TYPE") or "").upper()
    warranty_type = header.get("WARRANTY_TYPE")
    if return_type == "W" and not warranty_type:
        warranty_type = "C"

    ship_addr = str(header.get("SHIP_ADDR_ID") or "").strip()
    if not ship_addr:
        raise ValueError("SHIP_ADDR_ID is required")

    try:
        store_front = int(str(payload.get("store_front") or "").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("store_front is required") from exc

    lang_code = str(payload.get("lang_code") or "en")
    user_id = payload.get("kolc_user_id") or header.get("KOLC_USER_ID")
    if user_id in (None, ""):
        raise ValueError("KOLC_USER_ID is required")

    pool = get_pool()
    with pool.acquire() as conn:
        try:
            return _create_rma_in_transaction(
                conn,
                header,
                lines,
                return_type,
                warranty_type,
                ship_addr,
                store_front,
                lang_code,
                user_id,
            )
        except Exception:
            conn.rollback()
            raise


def _create_rma_in_transaction(
    conn,
    header: dict[str, Any],
    lines: list[Any],
    return_type: str,
    warranty_type: Any,
    ship_addr: str,
    store_front: int,
    lang_code: str,
    user_id: Any,
) -> dict[str, Any]:
    with conn.cursor() as cur:
        return_material_id = _next_return_material_id(cur)
        header_row = {
            "RETURN_MATERIAL_ID": return_material_id,
            "CUST_ID": header.get("CUST_ID"),
            "SITE_ID": header.get("SITE_ID"),
            "KOLC_USER_ID": header.get("KOLC_USER_ID"),
            "USER_NAME": header.get("USER_NAME"),
            "USER_TITLE": header.get("USER_TITLE"),
            "USER_EMAIL": header.get("USER_EMAIL"),
            "USER_PHONE_NUM": header.get("USER_PHONE_NUM"),
            "CUST_REF_NUM": header.get("CUST_REF_NUM"),
            "RETURN_TYPE": return_type,
            "WARRANTY_TYPE": warranty_type,
            "SHIP_ADDR_ID": ship_addr,
            "STATUS": header.get("STATUS") or "SUBMITTED",
            "IFS_RMA_NUM": header.get("IFS_RMA_NUM") or 0,
            "STORE_FRONT_ID": store_front,
            "LANG_CODE": lang_code,
            "CREATED_BY": user_id,
            "CREATION_DATE": datetime.now(),
        }
        _insert_row(cur, HEADER_TABLE, header_row)

        created_lines = []
        for index, line in enumerate(lines, start=1):
            if not isinstance(line, dict):
                continue
            line_id = int(line.get("RETURN_MATERIAL_LINE_ID") or index)
            reason_code = line.get("RETURN_REASON_CODE")
            if return_type == "W" and not str(reason_code or "").strip():
                reason_code = "KOLC"
            line_row = {
                "RETURN_MATERIAL_ID": return_material_id,
                "RETURN_MATERIAL_LINE_ID": line_id,
                "PART_ID": line.get("PART_ID"),
                "PART_DESCR": line.get("PART_DESCR"),
                "QTY_TO_RETURN": line.get("QTY_TO_RETURN"),
                "RETURN_REASON_CODE": reason_code,
                "RETURN_REASON": line.get("RETURN_REASON"),
                "SERIAL_LOT_NUM": line.get("SERIAL_LOT_NUM"),
                "IFS_ORDER_NUM": line.get("IFS_ORDER_NUM"),
                "IFS_ORDER_LINE_NO": line.get("IFS_ORDER_LINE_NO"),
                "IFS_ORDER_REL_NO": line.get("IFS_ORDER_REL_NO"),
                "IFS_ORDER_LINE_ITEM": line.get("IFS_ORDER_LINE_ITEM"),
                "PO_NUM": line.get("PO_NUM"),
                "IFS_INVOICE_NO": line.get("IFS_INVOICE_NO"),
                "IFS_INVOICE_ITEM_ID": line.get("IFS_INVOICE_ITEM_ID"),
                "IFS_INVOICE_SERIES_ID": line.get("IFS_INVOICE_SERIES_ID"),
                "CREATED_BY": user_id,
                "CREATION_DATE": datetime.now(),
            }
            _insert_row(cur, LINE_TABLE, line_row)
            created_lines.append(line_row)

        if created_lines == []:
            raise ValueError("header and lines are required")

        cur.callproc(
            f"{PKG}.create_rma",
            [return_material_id, user_id, store_front, lang_code],
        )
        cur.execute(
            f"""
            SELECT IFS_RMA_NUM, ERROR_MESSAGE
            FROM {HEADER_TABLE}
            WHERE RETURN_MATERIAL_ID = :id
            """,
            id=return_material_id,
        )
        row = cur.fetchone() or (0, None)
        ifs_rma_num = row[0] or 0
        error_message = row[1]
        if not ifs_rma_num:
            if not error_message:
                cur.execute(
                    f"""
                    SELECT ERROR_MESSAGE
                    FROM {LINE_TABLE}
                    WHERE RETURN_MATERIAL_ID = :id
                      AND ERROR_MESSAGE IS NOT NULL
                      AND ROWNUM = 1
                    """,
                    id=return_material_id,
                )
                line_row = cur.fetchone()
                if line_row:
                    error_message = line_row[0]
            raise ValueError(error_message or "IFS did not create an RMA number")
        conn.commit()

    return {
        "RETURN_MATERIAL_ID": return_material_id,
        "IFS_RMA_NUM": ifs_rma_num,
        "lines": created_lines,
    }


def _normalize_invoice_path(path: str) -> str:
    """Map an IFS path onto the mounted invoice share."""
    raw = (path or "").strip().replace("\\", "/")
    while "//" in raw:
        raw = raw.replace("//", "/")
    if raw.startswith("/"):
        raw = "/" + raw.lstrip("/")
    else:
        raw = "/" + raw
    lowered = raw.lower()
    share = "/mplwcutlb/shares/"
    if lowered == share.rstrip("/") or lowered.startswith(share):
        raw = "/landarc/" + raw[len(share):]
        lowered = raw.lower()
    for service in ("IFS1P", "IFS1G"):
        root = f"/landarc/{service}/Invoice"
        short = f"/{service}/Invoice"
        if _path_has_prefix(lowered, root.lower()):
            return root + raw[len(root):]
        if _path_has_prefix(lowered, short.lower()):
            return root + raw[len(short):]
    return raw


def _path_has_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def read_invoice_file(path: str) -> tuple[bytes, str, str]:
    """Open an invoice PDF or XML returned by get_rma_item_history_fnc (INV_FILE / XML_PATH)."""
    raw = _normalize_invoice_path(path)
    if raw == "" or "\x00" in raw or ".." in Path(raw).parts:
        raise ValueError("Invoice file path is not allowed")
    candidate = Path(raw).resolve()
    allowed = (Path("/landarc/IFS1P/Invoice").resolve(), Path("/landarc/IFS1G/Invoice").resolve())
    if not any(candidate == root or root in candidate.parents for root in allowed):
        raise ValueError("Invoice file path is not allowed")
    if candidate.suffix.lower() not in {".pdf", ".xml"} or not candidate.is_file():
        raise ValueError("Invoice file was not found")
    mime = "application/pdf" if candidate.suffix.lower() == ".pdf" else "application/xml"
    filename = candidate.name.replace('"', "").replace("\r", "").replace("\n", "")
    return candidate.read_bytes(), mime, filename or "invoice"


def attachment_dir(oracle_service: str) -> str:
    """Customer uploads live on the IFS share: IFS1G staging, IFS1P production."""
    service = (oracle_service or "").strip().upper()
    if service in {"IFS1G", "IFS1P"}:
        return f"/landutlb/shares/{service}/rma"
    return "var/rma"


def save_document(meta: dict[str, Any], filename: str, content: bytes, upload_dir: str) -> dict[str, Any]:
    if len(content) < 1 or len(content) > MAX_FILE_BYTES:
        raise ValueError("Each attachment must be 15MB or smaller")
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError("Allowed file types: " + ", ".join(sorted(ALLOWED_EXTENSIONS)))

    return_material_id = int(meta.get("RETURN_MATERIAL_ID") or 0)
    line_id = int(meta.get("RETURN_MATERIAL_LINE_ID") or 0)
    document_name = str(meta.get("DOCUMENT_NAME") or filename)
    original_name = str(meta.get("ORIGINAL_FILE_NAME") or filename)
    file_length = int(meta.get("FILE_LENGTH") or len(content))
    kolc_user_id = meta.get("KOLC_USER_ID")

    dest_dir = Path(upload_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / Path(document_name).name
    dest.write_bytes(content)

    pool = get_pool()
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            _insert_row(
                cur,
                DOCS_TABLE,
                {
                    "RETURN_MATERIAL_ID": return_material_id,
                    "RETURN_MATERIAL_LINE_ID": line_id,
                    "DOCUMENT_NAME": document_name,
                    "ORIGINAL_FILE_NAME": original_name,
                    "FILE_LENGTH": file_length,
                    "KOLC_USER_ID": kolc_user_id,
                    "CREATION_DATE": datetime.now(),
                },
            )
            conn.commit()

    return {
        "RETURN_MATERIAL_ID": return_material_id,
        "RETURN_MATERIAL_LINE_ID": line_id,
        "DOCUMENT_NAME": document_name,
        "stored_path": str(dest),
    }
