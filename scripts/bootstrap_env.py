#!/usr/bin/env python3
"""Create .env on the server from existing dbtest_thick.py credentials.

Reads only local files on the EC2 host. Does not print secrets.
"""
from __future__ import annotations

import re
import secrets
from pathlib import Path

HOME = Path.home()
APP_DIR = HOME / "adobe-middleware"
DBTEST = HOME / "dbtest_thick.py"
ENV_PATH = APP_DIR / ".env"


def extract(pattern: str, text: str, default: str = "") -> str:
    match = re.search(pattern, text)
    return match.group(1) if match else default


def main() -> None:
    if not DBTEST.exists():
        raise SystemExit(f"Missing {DBTEST}")

    text = DBTEST.read_text(encoding="utf-8")
    host = extract(r'makedsn\("([^"]+)"', text, "10.2.3.34")
    port = extract(r'makedsn\("[^"]+",\s*(\d+)', text, "1521")
    service = extract(r'service_name="([^"]+)"', text, "IFS1T")
    user = extract(r'user="([^"]+)"', text)
    password = extract(r'password="([^"]+)"', text)
    table = extract(r'TABLE\s*=\s*"([^"]+)"', text, "KATUNAPP.MTK_SALES_PRICE_LIST_PART")

    if not user or not password:
        raise SystemExit("Could not extract Oracle user/password from dbtest_thick.py")

    api_key = secrets.token_urlsafe(24)
    content = f"""APP_NAME=Katun Adobe Middleware
APP_ENV=dev
API_HOST=0.0.0.0
API_PORT=8000
API_KEY={api_key}

ORACLE_HOST={host}
ORACLE_PORT={port}
ORACLE_SERVICE={service}
ORACLE_USER={user}
ORACLE_PASSWORD={password}
ORACLE_CLIENT_LIB_DIR={HOME / "instantclient_19_24"}
ORACLE_POOL_MIN=1
ORACLE_POOL_MAX=4

PRICE_TABLE={table}
PRICE_CACHE_TTL_SECONDS=60
"""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    ENV_PATH.write_text(content, encoding="utf-8")
    ENV_PATH.chmod(0o600)
    print(f"Wrote {ENV_PATH} (chmod 600). API_KEY generated.")


if __name__ == "__main__":
    main()
