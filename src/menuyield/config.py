import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///menuyield.db"
    admin_token: str = ""
    ondc_subscriber_id: str = ""
    ondc_unique_key_id: str = ""
    ondc_signing_private_key: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ.get("MENUYIELD_DATABASE_URL", cls.database_url),
            admin_token=os.environ.get("MENUYIELD_ADMIN_TOKEN", ""),
            ondc_subscriber_id=os.environ.get("ONDC_SUBSCRIBER_ID", ""),
            ondc_unique_key_id=os.environ.get("ONDC_UNIQUE_KEY_ID", ""),
            ondc_signing_private_key=os.environ.get("ONDC_SIGNING_PRIVATE_KEY", ""),
        )
