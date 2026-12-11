# Katun Adobe Middleware (dev)

FastAPI adapter between Oracle IFS (`KATUNAPP.MTK_SALES_PRICE_LIST_PART`) and Magento.

## Endpoints

- `GET /health` — app + Oracle ping
- `GET /prices/stats` — row counts (requires `X-API-Key`)
- `GET /prices?catalog_no=61474&price_list_no=LABESPRTIV&site_id=281` — live lookup
- `GET /prices/delta?since=2025-12-01T00:00:00` — incremental rows for Magento import

Each price row includes a `magento` object mapped to:
`PART_ID`, `CUST_ID`, `SITE_ID`, `REGULAR_PRICE`, `FINAL_PRICE`, `PRICE_LIST`.

`CUST_ID` is empty until `PRICE_LIST_NO` → Magento company mapping is confirmed.

## Run

```bash
cd ~/adobe-middleware
source .venv/bin/activate
export LD_LIBRARY_PATH=$HOME/instantclient_19_24
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Or via systemd: `sudo systemctl status adobe-middleware`

## Oracle wrong-password guard

A wrong IFS password (`ORA-01017`) is tried **once**, then logons stop, so the account cannot lock (`ORA-28000`) from retries. This covers opening the pool, and also new connections from a pool that is already open, e.g. when Katun changes the password while the middleware is running. The first failure writes `var/oracle-guard/<primary|secondary>.bad-logon`, which holds a SHA-256 of user + password + database, never the password itself. All uvicorn workers read it, and a file lock lets only one worker log on at a time.

`/health` then reports "logons to Oracle primary are stopped". To recover, do one of:

- put the right password in `.env` and restart: a changed login clears the marker by itself
- or delete the marker file and restart

A locked account or a network error is still retried every 60 seconds, so the middleware reconnects by itself once IFS unlocks the account.

Tests: `pip install pytest && python -m pytest -q`
