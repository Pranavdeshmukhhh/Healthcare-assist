"""
Application configuration via pydantic-settings.

Fail-closed behaviour:
  - HINDSIGHT_API_KEY is required at startup.
  - JWT_SECRET must not be the default value.
  - Both checks are skipped when DEMO_MODE=true.
  - GROQ_API_KEY is optional (built-in rule engine is the fallback).
  - Telegram keys are optional (alerts are silently skipped when absent).

Never log the values of any secret fields.
"""
import logging
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("clinic.config")

_WEAK_JWT_SUBSTRINGS: tuple[str, ...] = (
    "change-me",
    "changeme",
    "default",
    "local-dev",
    "secret",
    "example",
    "your_",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── Runtime mode ─────────────────────────────────────────────────────────
    DEMO_MODE: bool = False

    # ── Hindsight (required unless DEMO_MODE=true) ────────────────────────────
    HINDSIGHT_API_KEY: str = ""
    HINDSIGHT_BASE_URL: str = "https://api.hindsight.vectorize.io"

    # ── Groq (optional — built-in clinical rule engine used when absent) ──────
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-120b"

    # ── Telegram (optional) ──────────────────────────────────────────────────
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""

    # ── Database ─────────────────────────────────────────────────────────────
    MIGRATION_DATABASE_URL: str = ""
    DATABASE_URL: str = ""
    DB_PATH: str = "clinic.db"

    # ── Outbox Worker ────────────────────────────────────────────────────────
    OUTBOX_WORKER_ENABLED: bool = False
    OUTBOX_MAX_RETRIES: int = 5

    # ── Observability ────────────────────────────────────────────────────────
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""

    # ── Authentication ────────────────────────────────────────────────────────
    # Change this to a random 32+ byte hex string in production.
    JWT_SECRET: str = "change-me-in-production"
    JWT_EXPIRE_HOURS: int = 24

    # ── CORS ─────────────────────────────────────────────────────────────────
    # Comma-separated list of allowed origins.
    CORS_ORIGINS: str = "http://localhost:8000,http://127.0.0.1:8000"

    # ── Rate limiting ─────────────────────────────────────────────────────────
    # Set to false in tests / DEMO_MODE to avoid spurious 429s.
    RATELIMIT_ENABLED: bool = True

    # ── External drug lookup (NIH RxNorm + OpenFDA) ──────────────────────────
    # Enabled automatically when DEMO_MODE=false; set true to allow in DEMO_MODE.
    LIVE_DRUG_LOOKUP: bool = False

    # ── Derived convenience flags (booleans, never expose secrets) ────────────
    @property
    def hindsight_configured(self) -> bool:
        return bool(self.HINDSIGHT_API_KEY)

    @property
    def groq_configured(self) -> bool:
        return bool(self.GROQ_API_KEY) and not self.GROQ_API_KEY.startswith("your_")

    @property
    def telegram_configured(self) -> bool:
        return bool(self.TELEGRAM_BOT_TOKEN) and bool(self.TELEGRAM_CHAT_ID)

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @staticmethod
    def _normalize_db_url(raw: str) -> str:
        url = raw.strip()
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url[len("postgresql://"):]
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url[len("postgres://"):]
        return url

    @property
    def effective_database_url(self) -> str:
        """Return runtime SQLAlchemy URL (`DATABASE_URL` or fallback `sqlite:///{DB_PATH}`)."""
        url = self._normalize_db_url(self.DATABASE_URL)
        return url or f"sqlite:///{self.DB_PATH}"

    @property
    def effective_migration_database_url(self) -> str:
        """Return DDL owner URL (`MIGRATION_DATABASE_URL` if set, else `effective_database_url`)."""
        url = self._normalize_db_url(self.MIGRATION_DATABASE_URL)
        return url or self.effective_database_url

    # ── Startup validation ────────────────────────────────────────────────────
    def validate_for_startup(self) -> None:
        """
        Fail closed if required production secrets are missing, short (<32 chars),
        or contain weak/placeholder substrings when `DEMO_MODE=false`.
        """
        if self.DEMO_MODE:
            return  # skip all required-key checks in demo / test mode

        errors: list[str] = []

        if not self.HINDSIGHT_API_KEY:
            errors.append(
                "  • HINDSIGHT_API_KEY is not set.\n"
                "    Set it in your .env file, or run in demo mode:\n"
                "      DEMO_MODE=true uvicorn app.main:app"
            )

        secret = (self.JWT_SECRET or "").strip()
        secret_l = secret.lower()
        if not secret or len(secret) < 32 or any(sub in secret_l for sub in _WEAK_JWT_SUBSTRINGS):
            errors.append(
                "  • JWT_SECRET is missing, shorter than 32 characters, or uses a placeholder value.\n"
                "    Generate a secure random secret:\n"
                "      python -c \"import secrets; print(secrets.token_hex(32))\"\n"
                "    and set JWT_SECRET=<value> in your .env file."
            )

        if errors:
            raise SystemExit(
                "\n\n❌  Production startup checks failed:\n\n" + "\n\n".join(errors)
            )


def validate_for_startup(cfg: Settings | None = None) -> None:
    """Validate provided (or global) Settings for production startup readiness."""
    (cfg or settings).validate_for_startup()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached, startup-validated application settings singleton."""
    cfg = Settings()
    cfg.validate_for_startup()
    return cfg


# Convenience alias — import `settings` directly in modules.
settings: Settings = get_settings()
