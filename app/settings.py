import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    provider_base_url: str = os.getenv(
        "ZIBAL_BASE_URL", "https://gateway.zibal.ir/v1"
    ).rstrip("/")
    merchant: str = os.getenv("ZIBAL_MERCHANT", "")
    public_base_url: str = os.getenv("PUBLIC_BASE_URL", "https://getmirza.ir").rstrip(
        "/"
    )
    mongo_uri: str = os.getenv("MONGO_URI", "mongodb://mongo:27017/")
    mongo_database: str = os.getenv("ZIBAL_MONGO_DATABASE", "mirza_zibal")
    legacy_database_path: str = os.getenv("ZIBAL_DB", "/data/zibal.sqlite3")


settings = Settings()
