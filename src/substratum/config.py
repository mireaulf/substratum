"""Runtime configuration, loaded from the environment.

Settings are grouped by the subsystem that owns them.  Anything that differs
between local development and Cloud Run lives here, so no module reaches for
``os.environ`` directly.
"""

from __future__ import annotations

import functools
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parents[1]


def default_topics_path() -> Path:
    """Where to find topics.yaml.

    Checked in order because the answer differs by environment: a container has
    no source tree, so a path relative to the repo resolves to nothing and the
    first classification would crash.
    """
    candidates = (
        Path.cwd() / "config" / "topics.yaml",      # container WORKDIR, or repo root
        REPO_ROOT / "config" / "topics.yaml",       # editable install from source
        PACKAGE_ROOT / "default_topics.yaml",       # always present in the wheel
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[-1]


class Settings(BaseSettings):
    # Everything is SUBSTRATUM_-prefixed so ambient vars such as ENVIRONMENT or
    # MODEL cannot silently reconfigure the app.
    model_config = SettingsConfigDict(
        env_prefix="SUBSTRATUM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- core -----------------------------------------------------------
    environment: str = "development"
    database_url: str = "postgresql+asyncpg://localhost/substratum"
    session_secret: str = "dev-only-insecure-change-me"
    # Fernet key protecting stored refresh tokens. Deliberately has no default:
    # a default would mean shipping a known key.
    token_encryption_key: str | None = None
    timezone: str = "America/Montreal"

    # --- classification -------------------------------------------------
    anthropic_api_key: str | None = Field(
        default=None,
        # Honour the conventional unprefixed name too.
        validation_alias=AliasChoices("SUBSTRATUM_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    )
    # Opus by default. Classification is high volume, so if cost matters more
    # than accuracy here, set SUBSTRATUM_MODEL=claude-haiku-4-5 (5x cheaper in,
    # 5x cheaper out) and compare results with `substratum classify-file`.
    model: str = "claude-opus-5"
    topics_path: Path = Field(default_factory=default_topics_path)

    # --- google oauth ---------------------------------------------------
    # Two distinct clients: one proves who you are, one grants mailbox access.
    signin_client_id: str | None = None
    signin_client_secret: str | None = None
    gmail_client_id: str | None = None
    gmail_client_secret: str | None = None
    public_base_url: str = "http://localhost:8000"

    # Comma-separated addresses seeded into `allowed_emails` on first run.
    bootstrap_admins: str = ""

    # --- google cloud ---------------------------------------------------
    gcp_project: str | None = None
    gcp_location: str = "northamerica-northeast1"
    kms_key_name: str | None = None
    pubsub_topic: str | None = None
    tasks_queue: str | None = None
    worker_base_url: str | None = None
    tasks_service_account: str | None = None
    # Service accounts permitted to invoke the worker's OIDC-protected routes.
    pubsub_push_service_account: str | None = None

    # --- limits ---------------------------------------------------------
    backfill_max_messages: int = Field(default=500, ge=1)
    board_horizon_days: int = Field(default=5, ge=1, le=30)

    @property
    def bootstrap_admin_list(self) -> list[str]:
        return [e.strip().lower() for e in self.bootstrap_admins.split(",") if e.strip()]


@functools.lru_cache
def get_settings() -> Settings:
    return Settings()
