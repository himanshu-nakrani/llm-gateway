"""Runtime configuration; correctness never depends on process-local state."""

from __future__ import annotations
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    environment: str = "development"
    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/llm_gateway_dev"
    redis_url: str = "redis://localhost:6379/0"
    redis_socket_connect_timeout_seconds: float = 1.0
    redis_socket_timeout_seconds: float = 1.0
    operator_elevation_ttl_seconds: int = 300
    body_log_ttl_seconds: int = 86400
    idempotency_replay_timeout_seconds: float = 30.0
    idempotency_poll_interval_seconds: float = 0.01
    cancellation_cleanup_timeout_seconds: float = 5.0
    simulator_enabled: bool = True
    simulator_base_url: str | None = None
    quota_enabled: bool = True
    auto_migrate: bool = True
    seed_demo_data: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
