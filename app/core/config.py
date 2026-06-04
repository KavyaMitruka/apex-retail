"""Centralised env-driven settings (Pydantic v2).

All tunables that affect business logic are surfaced here so ops can change
behaviour without editing code (see docker-compose.yml env block).
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = Field(
        default="postgresql+asyncpg://storeintel:storeintel@db:5432/storeintel",
        alias="DATABASE_URL",
    )
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # --- Edge-case knobs ----------------------------------------------------
    # POS correlation: any visitor seen in BILLING zone within this many
    # seconds *before* a POS transaction counts as a converted visitor.
    pos_correlation_window_sec: int = Field(default=300, alias="POS_CORRELATION_WINDOW_SEC")

    # /health reports STALE_FEED if last ingested event is older than this.
    stale_feed_threshold_sec: int = Field(default=600, alias="STALE_FEED_THRESHOLD_SEC")

    # Idempotent ingest contract: API rejects batches larger than this.
    ingest_max_batch: int = 500


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
