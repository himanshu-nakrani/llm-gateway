"""Runtime configuration; correctness never depends on process-local state."""

from __future__ import annotations
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

from gateway.contracts import DataClass


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    environment: str = "development"
    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/llm_gateway_dev"
    redis_url: str = "redis://localhost:6379/0"
    policy_cache_ttl_seconds: int = 5
    default_data_class: DataClass = DataClass.CUSTOMER
    default_access_scope: str = "default"
    quota_per_minute: int = 60
    operator_elevation_ttl_seconds: int = 300
    request_body_logging: bool = False
    simulator_enabled: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
