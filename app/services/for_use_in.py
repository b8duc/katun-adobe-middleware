from __future__ import annotations

from typing import Any

import oracledb
from pydantic import BaseModel, Field

from app.core.oracle import get_pool

GROUPS = ("1", "2")
LANG = "en"
MAX_PARTS = 25


class ForUseInPart(BaseModel):
    part_no: str
    manufacturer_id: str


class ForUseInRequest(BaseModel):
    contract: str
    world_segment: str
    parts: list[ForUseInPart] = Field(default_factory=list)


def models_for_parts(contract: str, world_segment: str, parts: list[ForUseInPart]) -> list[dict[str, Any]]:
    """Models from GET_MODELS_FOR_PART_FNC for groups 1 and 2, language en."""
    if len(parts) > MAX_PARTS:
        raise ValueError(f"Max {MAX_PARTS} parts per request")
    contract = contract.strip()
    world_segment = world_segment.strip().upper()
    pool = get_pool()
    items: list[dict[str, Any]] = []
    with pool.acquire() as conn:
        with conn.cursor() as cur:
            for part in parts:
                part_no = part.part_no.strip()
                manufacturer_id = part.manufacturer_id.strip().upper()
                models = (
                    _models(cur, contract, world_segment, part_no, manufacturer_id)
                    if part_no and manufacturer_id
                    else []
                )
                items.append(
                    {
                        "part_no": part_no,
                        "manufacturer_id": manufacturer_id,
                        "models": models,
                    }
                )
    return items


def _models(cur, contract: str, world_segment: str, part_no: str, manufacturer_id: str) -> list[str]:
    cur.execute(
        """
        SELECT DISTINCT oem_seqno
        FROM KTNA.KTNA_WORKING_CATALOG_REV2
        WHERE contract = :contract
          AND part_no = :part_no
          AND manufacturer_id = :manufacturer_id
        """,
        contract=contract,
        part_no=part_no,
        manufacturer_id=manufacturer_id,
    )
    seqnos = [row[0] for row in cur.fetchall() if row[0] is not None]
    names: dict[str, str] = {}
    for seqno in seqnos:
        for group in GROUPS:
            cursor = cur.callfunc(
                "KOLC.KOLC_PART_SEARCH_PKG.GET_MODELS_FOR_PART_FNC",
                oracledb.CURSOR,
                [seqno, manufacturer_id, part_no, group, LANG, world_segment, contract],
            )
            columns = [col[0] for col in cursor.description]
            name_index = columns.index("MODEL_NAME")
            for row in cursor.fetchall():
                name = "" if row[name_index] is None else str(row[name_index]).strip()
                if name:
                    names[name] = name
            cursor.close()
    return list(names.values())
