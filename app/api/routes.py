from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response

from app.core.config import Settings, get_settings
from app.core.oracle import connection_for_api_key, current_read_only, current_service, reset_connection, use_connection
from app.services import currency as currency_service
from app.services import prices as price_service
from app.services import rma as rma_service
from app.services import store_front_configs as store_front_configs_service
from app.services.for_use_in import ForUseInRequest, models_for_parts

router = APIRouter()


def require_api_key(
    x_api_key: Optional[str] = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    if not (settings.api_key or settings.api_key_2):
        raise HTTPException(status_code=503, detail="API key is not configured")
    name = connection_for_api_key(x_api_key or "", settings)
    if name is None:
        raise HTTPException(status_code=401, detail="Invalid API key")
    if name == "secondary" and not settings.oracle2_enabled():
        raise HTTPException(status_code=503, detail="Second Oracle connection is not configured")
    use_connection(name)



def require_oracle_writable(settings: Settings = Depends(get_settings)) -> None:
    if current_read_only():
        raise HTTPException(
            status_code=403,
            detail=f"Oracle {current_service()} is read-only for the middleware; RMA writes are disabled",
        )

@router.get("/health")
def health(settings: Settings = Depends(get_settings)):
    payload = {
        "status": "ok",
        "app": settings.app_name,
        "env": settings.app_env,
        "oracle": {"ok": False},
        "oracles": {},
    }
    for name in settings.oracle_names():
        token = use_connection(name)
        try:
            payload["oracles"][name] = {
                "ok": True,
                "service": current_service(),
                "read_only": current_read_only(),
                **price_service.ping_oracle(),
            }
        except Exception as exc:  # noqa: BLE001
            payload["status"] = "degraded"
            payload["oracles"][name] = {
                "ok": False,
                "service": current_service(),
                "error": str(exc).splitlines()[0][:300],
            }
        finally:
            reset_connection(token)
    payload["oracle"] = payload["oracles"].get("primary", {"ok": False})
    return payload


@router.get("/prices/stats", dependencies=[Depends(require_api_key)])
def price_stats():
    return price_service.get_table_stats()


@router.get("/prices", dependencies=[Depends(require_api_key)])
def get_prices(
    cust_id: str = Query(..., description="IFS customer id (Magento company ifs_customer_id)"),
    catalog_no: str = Query(..., description="Comma-separated PART_ID values"),
    site_id: Optional[str] = Query(None),
    price_list: Optional[str] = Query(None),
):
    """Refresh offering (throttled), then SELECT the requested parts."""
    catalogs = [c.strip() for c in catalog_no.split(",") if c.strip()]
    if not catalogs:
        raise HTTPException(status_code=400, detail="catalog_no is required")
    if len(catalogs) > 100:
        raise HTTPException(status_code=400, detail="Max 100 catalog_no values per request")
    rows = price_service.lookup_prices(
        catalogs,
        cust_id=cust_id,
        site_id=site_id,
        price_list=price_list,
    )
    return {"count": len(rows), "prices": rows}



@router.get("/prices/all", dependencies=[Depends(require_api_key)])
def get_all_prices(
    cust_id: str = Query(..., description="IFS customer id"),
    site_id: Optional[str] = Query(None),
    price_list: Optional[str] = Query(None),
    limit: int = Query(5000, ge=1, le=5000),
    offset: int = Query(0, ge=0),
):
    """Refresh offering on offset=0, then SELECT one page."""
    rows = price_service.lookup_all_prices(
        cust_id=cust_id,
        site_id=site_id,
        price_list=price_list,
        limit=limit,
        offset=offset,
    )
    return {
        "count": len(rows),
        "offset": offset,
        "limit": limit,
        "has_more": len(rows) >= limit,
        "prices": rows,
    }


@router.get("/prices/delta", dependencies=[Depends(require_api_key)])
def get_price_delta(
    cust_id: str = Query(..., description="IFS customer id"),
    since: datetime = Query(..., description="ISO datetime, e.g. 2025-12-01T00:00:00"),
    site_id: Optional[str] = Query(None),
    price_list: Optional[str] = Query(None),
    limit: int = Query(5000, ge=1, le=50000),
):
    rows = price_service.get_delta(
        since=since,
        cust_id=cust_id,
        site_id=site_id,
        price_list=price_list,
        limit=limit,
    )
    return {
        "count": len(rows),
        "since": since.isoformat(sep=" ", timespec="seconds"),
        "magento_rows": [r["magento"] for r in rows],
        "prices": rows,
    }



@router.get("/store-front-configs", dependencies=[Depends(require_api_key)])
def store_front_configs(
    store_front_id: Optional[str] = Query(None, description="Optional IFS store front id filter"),
):
    """KOLC.KOLC_STORE_FRONT_CONFIGS — Magento syncs once (or on cron), then reads locally."""
    try:
        rows = store_front_configs_service.list_configs(store_front_id)
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc
    return {"count": len(rows), "configs": rows}


@router.post("/for-use-in/models", dependencies=[Depends(require_api_key)])
def for_use_in_models(payload: ForUseInRequest):
    """Models for a part from KOLC_PART_SEARCH_PKG, groups 1 and 2, language en."""
    if len(payload.parts) > 25:
        raise HTTPException(status_code=400, detail="Max 25 parts per request")
    try:
        items = models_for_parts(payload.contract, payload.world_segment, payload.parts)
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc
    return {"count": len(items), "items": items}




@router.get("/currency-rate/mexico", dependencies=[Depends(require_api_key)])
def mexico_currency_rate(
    date: date = Query(..., description="Rate date, YYYY-MM-DD"),
):
    """MXN → USD via KTNA.KTNA_PRICE_LIST_UPDATE.Get_Mexico_Currency_Rate."""
    try:
        rate = currency_service.get_mexico_rate(date)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc).splitlines()[0][:300]) from exc
    if rate is None:
        raise HTTPException(status_code=404, detail="No Mexico currency rate")
    return {"rate": rate}


@router.get("/currency-rate", dependencies=[Depends(require_api_key)])
def currency_rate(
    site_id: str = Query(..., description="IFS site id"),
    currency_code: str = Query(..., description="Source currency, e.g. EUR"),
    date: date = Query(..., description="Rate date, YYYY-MM-DD"),
    currency_type: int = Query(1, ge=1, le=2, description="IFS currency type; Magento tries 1 then 2"),
):
    """Other currencies via KATUNAPP.CURRENCY_RATE_API.Get_Currency_Rate."""
    site_id = site_id.strip()
    currency_code = currency_code.strip().upper()
    if not site_id or not currency_code:
        raise HTTPException(status_code=400, detail="site_id and currency_code are required")
    try:
        rate = currency_service.get_currency_rate(
            site_id=site_id,
            currency_code=currency_code,
            currency_type=currency_type,
            rate_date=date,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc).splitlines()[0][:300]) from exc
    if rate is None:
        raise HTTPException(status_code=404, detail="No currency rate")
    return {"rate": rate}


def _oracle_http_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=502, detail=str(exc).splitlines()[0][:300])


@router.get("/rma/history", dependencies=[Depends(require_api_key)])
def rma_history(
    cust_id: str = Query(..., description="IFS customer id"),
    lang_code: str = Query("en"),
    store_front: str = Query(..., description="Store front id"),
):
    """KOLC.KOLC_RETURN_MATERIALS_PKG.get_cust_rma_history_summary"""
    try:
        return JSONResponse(rma_service.get_history(cust_id.strip(), lang_code.strip(), store_front.strip()))
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc


@router.get("/rma/detail", dependencies=[Depends(require_api_key)])
def rma_detail(
    rma_num: str = Query(...),
    lang_code: str = Query("en"),
):
    """KOLC.KOLC_RETURN_MATERIALS_PKG.get_rma_item_history_fnc"""
    rma_num = rma_num.strip()
    if not rma_num.isdigit():
        raise HTTPException(status_code=400, detail="rma_num must be numeric")
    try:
        return JSONResponse(rma_service.get_detail(rma_num, lang_code.strip()))
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc


@router.get("/rma/eligible-orders", dependencies=[Depends(require_api_key)])
def rma_eligible_orders(
    cust_id: str = Query(...),
    part_id: str = Query(...),
    return_type: str = Query(..., description="R product return, W warranty"),
    store_front: str = Query(...),
):
    """KOLC.KOLC_RETURN_MATERIALS_PKG.get_order_drop_down_list"""
    try:
        return JSONResponse(
            rma_service.get_eligible_orders(
                cust_id.strip(),
                part_id.strip(),
                return_type.strip().upper(),
                store_front.strip(),
            )
        )
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc


@router.get("/rma/returned-orders", dependencies=[Depends(require_api_key)])
def rma_returned_orders(cust_id: str = Query(...)):
    """Orders already returned for this customer (KOLC lines with an IFS RMA number)."""
    try:
        return JSONResponse(rma_service.get_returned_orders(cust_id.strip()))
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc


@router.get("/rma/reasons", dependencies=[Depends(require_api_key)])
def rma_reasons(store_front_id: str = Query(...)):
    """KOLC.KOLC_RETURN_MATERIAL_REASON by store front."""
    try:
        return JSONResponse(rma_service.get_reasons(store_front_id.strip()))
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc


@router.post("/rma", dependencies=[Depends(require_api_key), Depends(require_oracle_writable)])
def rma_create(payload: dict[str, Any]):
    """Insert KOLC return header/lines, then create_rma."""
    try:
        return rma_service.create_rma(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc


@router.post("/rma/upload-check", dependencies=[Depends(require_api_key), Depends(require_oracle_writable)])
def rma_upload_check(payload: dict[str, Any]):
    """KOLC.KOLC_USER_PKG.is_maximum_upload_reached_fnc"""
    try:
        user_id = int(payload.get("user") or 0)
        current_uploads = int(payload.get("current_uploads") or 0)
        max_uploads = int(payload.get("max_uploads") or 200)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="user, current_uploads and max_uploads must be integers") from exc
    if user_id < 1:
        raise HTTPException(status_code=400, detail="user is required")
    try:
        reached = rma_service.is_upload_cap_reached(user_id, current_uploads, max_uploads)
        return {"is_max_reached": reached}
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc


@router.get("/rma/invoice-file", dependencies=[Depends(require_api_key)])
def rma_invoice_file(path: str = Query(...)):
    """Stream INV_FILE or XML_PATH from the invoice share."""
    try:
        content, mime, filename = rma_service.read_invoice_file(path)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=404, detail="Invoice file was not found") from exc
    return Response(
        content=content,
        media_type=mime,
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.post("/rma/documents", dependencies=[Depends(require_api_key), Depends(require_oracle_writable)])
async def rma_documents(
    meta: str = Form(...),
    file: UploadFile = File(...),
    settings: Settings = Depends(get_settings),
):
    """Save the file and insert KOLC.KOLC_RETURN_MATERIAL_DOCS."""
    import json

    try:
        meta_obj = json.loads(meta)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="meta must be JSON") from exc
    if not isinstance(meta_obj, dict):
        raise HTTPException(status_code=400, detail="meta must be a JSON object")
    content = await file.read()
    upload_dir = getattr(settings, "rma_upload_dir", "") or rma_service.attachment_dir(current_service())
    try:
        return rma_service.save_document(
            meta_obj,
            file.filename or "upload.bin",
            content,
            upload_dir,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise _oracle_http_error(exc) from exc
