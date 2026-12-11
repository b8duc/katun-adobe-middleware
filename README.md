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
