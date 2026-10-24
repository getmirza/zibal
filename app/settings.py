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
    # A payment Zibal still reports as "waiting for payment" after this many
    # minutes is recorded as expired. Zibal's payment page is valid for much
    # less, so a payer cannot complete it after this window.
    payment_expiry_minutes: int = int(os.getenv("ZIBAL_PAYMENT_EXPIRY_MINUTES", "60"))


settings = Settings()
