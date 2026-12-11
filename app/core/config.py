from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Katun Adobe Middleware"
    app_env: str = "dev"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_key: str = ""
    # Second Magento environment. This key never falls through to the first Oracle.
    api_key_2: str = ""

    oracle_host: str = "10.2.3.34"
    oracle_port: int = 1521
    oracle_service: str = "IFS1T"
    oracle_user: str = ""
    oracle_password: str = ""
    oracle_client_lib_dir: str = str(Path.home() / "instantclient_19_24")
    oracle_pool_min: int = 1
    oracle_pool_max: int = 4
    # IFS databases we may only read (e.g. IFS1G). Set ORACLE_READ_ONLY=false
    # only on a database where Katun has approved RMA writes.
    oracle_read_only: bool = False

    oracle2_host: str = ""
    oracle2_port: int = 1521
    oracle2_service: str = ""
    oracle2_user: str = ""
    oracle2_password: str = ""
    oracle2_read_only: bool = True
    oracle2_pool_min: int = 1
    oracle2_pool_max: int = 4

    price_table: str = "KATUNAPP.MTK_SALES_PRICE_LIST_PART"
    redis_url: str = ""
    price_cache_ttl_seconds: int = 60
    price_refresh_throttle_seconds: int = 900

    def oracle_names(self) -> list[str]:
        names = ["primary"]
        if self.oracle2_enabled():
            names.append("secondary")
        return names

    def oracle2_enabled(self) -> bool:
        return bool(
            self.api_key_2.strip()
            and self.oracle2_host.strip()
            and self.oracle2_service.strip()
            and self.oracle2_user.strip()
            and self.oracle2_password
        )

    def connection(self, name: str) -> dict[str, object]:
        if name == "secondary":
            return {
                "name": "secondary",
                "host": self.oracle2_host.strip(),
                "port": self.oracle2_port,
                "service": self.oracle2_service.strip(),
                "user": self.oracle2_user.strip(),
                "password": self.oracle2_password,
                "read_only": self.oracle2_read_only,
                "pool_min": self.oracle2_pool_min,
                "pool_max": self.oracle2_pool_max,
            }
        return {
            "name": "primary",
            "host": self.oracle_host,
            "port": self.oracle_port,
            "service": self.oracle_service,
            "user": self.oracle_user,
            "password": self.oracle_password,
            "read_only": self.oracle_read_only,
            "pool_min": self.oracle_pool_min,
            "pool_max": self.oracle_pool_max,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
