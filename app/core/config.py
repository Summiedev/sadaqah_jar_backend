from pathlib import Path
from typing import Any, Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Absolute path so settings load regardless of the current working
        # directory (uvicorn, celery, alembic, or pytest launched from the repo
        # root all resolve the same file instead of silently finding nothing).
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    APP_NAME: str
    ENV: str

    DATABASE_URL: str
    REDIS_URL: str

    JWT_SECRET: str

    # Shared secret used by Cloudflare Worker Cron Triggers when they call the
    # internal `/internal/cron/*` endpoints. Leaving it blank disables them.
    INTERNAL_CRON_SECRET: str = ""

    ACCESS_TOKEN_EXPIRE_MINUTES: int
    CORS_ORIGINS: Annotated[list[str], NoDecode] = []

    # Keep database and Redis concurrency bounded on the small production
    # VPS. These are explicit settings so deployment can tune capacity without
    # changing application code.
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: float = 30.0
    DB_POOL_RECYCLE: int = 1800
    # Pool warm-up: with a remote database every new TCP/TLS/pg handshake costs
    # 1-2s, so an empty pool shows up as intermittent multi-second responses.
    # Open this many connections at startup and reuse the most recently
    # returned one (LIFO) so the warm connections stay hot.
    DB_POOL_WARMUP_CONNECTIONS: int = 5
    DB_POOL_USE_LIFO: bool = True
    DB_STATEMENT_TIMEOUT_MS: int = 15000
    REDIS_MAX_CONNECTIONS: int = 50
    # Hosted Redis (Upstash free) bills per command. Reads are served from a
    # process cache and counter writes are batched; this cap bounds the daily
    # command spend and makes the app fall back to Postgres once reached.
    REDIS_DAILY_COMMAND_BUDGET: int = 8000
    CELERY_READINESS_REQUIRED: bool = False
    CELERY_INSPECT_TIMEOUT_SECONDS: float = 0.5

    # SMTP / email settings (used for verification & password-reset emails)
    SMTP_HOST: str = "localhost"
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    FROM_EMAIL: str = "noreply@mizan.app"

    # Public-facing base URL for email links (no trailing slash)
    APP_URL: str = "http://localhost:8000"

    GOOGLE_CLIENT_ID: str = ""

    RESEND_API_KEY: str = ""

    # Aladhan calculation method ID; 2 is ISNA. Override for the convention
    # used by your audience without changing application code.
    PRAYER_CALCULATION_METHOD: int = 2
    PRAYER_API_TIMEOUT_SECONDS: float = 10.0

    # Absolute path to a Firebase service-account JSON file. Keep this secret
    # out of source control; leaving both FCM settings blank makes push
    # delivery a no-op.
    FCM_SERVICE_ACCOUNT_PATH: str = ""
    # Firebase service-account JSON content. Preferred for Cloudflare
    # Containers where credentials are injected as Worker secrets instead of
    # bind-mounted files. Takes precedence over FCM_SERVICE_ACCOUNT_PATH.
    FCM_SERVICE_ACCOUNT_JSON: str = ""

    # Quran Foundation Content API. These are intentionally optional so local
    # development can run before the dataset import is configured.
    QF_CLIENT_ID: str = ""
    QF_CLIENT_SECRET: str = ""
    QF_ENV: str = "production"

    @field_validator("JWT_SECRET")
    @classmethod
    def validate_jwt_secret(cls, value: str) -> str:
        secret = value.strip()
        if len(secret) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters long")
        return secret

    @field_validator("ACCESS_TOKEN_EXPIRE_MINUTES")
    @classmethod
    def validate_access_token_expiry(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("ACCESS_TOKEN_EXPIRE_MINUTES must be greater than zero")
        return value

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            return [origin.strip() for origin in stripped.split(",") if origin.strip()]
        if isinstance(value, list):
            return [str(origin).strip() for origin in value if str(origin).strip()]
        raise ValueError("CORS_ORIGINS must be a comma-separated string or a list")


settings = Settings()

API_V1_PREFIX = "/api/v1"
