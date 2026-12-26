from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server
    APP_ENV: str = "development"
    PORT: int = 8000
    LOG_LEVEL: str = "INFO"

    # Database
    DATABASE_URL: str = "sqlite:///./tomato.db"
    REDIS_URL: str | None = None

    # Auth
    JWT_SECRET: str = "tomato-live-dev-secret-change-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440

    # Payments
    PAYMENT_WEBHOOK_SECRET: str = "whsec_aiopen_r2_test"
    PAYMENT_WEBHOOK_TOLERANCE_SECONDS: int = 300

    # Eval hook flag
    ENABLE_EVAL_HOOKS: bool = True

    # Dispatch configuration
    DISPATCH_RADIUS_KM: float = 5.0
    DISPATCH_MAX_RADIUS_KM: float = 15.0
    DISPATCH_OFFER_TIMEOUT_SECONDS: int = 30
    DISPATCH_MAX_ATTEMPTS: int = 10
    DISPATCH_WORKER_COUNT: int = 4
    DISPATCH_REAPER_INTERVAL_SECONDS: float = 1.0
    RIDER_OFFLINE_SECONDS: int = 60
    DEFAULT_RIDER_CAPACITY: int = 2
    AVERAGE_RIDER_SPEED_KMH: float = 24.0

    # Bonus: Batching & Surge
    ENABLE_ORDER_BATCHING: bool = True
    BATCH_PICKUP_MAX_KM: float = 1.5
    BATCH_DROPOFF_MAX_KM: float = 2.5
    ENABLE_SURGE_AWARENESS: bool = True

    # Bonus: Rate Limiting
    ENABLE_RATE_LIMITING: bool = True
    RATE_LIMIT_DEFAULT_PER_MINUTE: int = 600
    RATE_LIMIT_LOCATION_PER_MINUTE: int = 2400

    # AI Support (optional LLM providers)
    OPENAI_API_KEY: str | None = None
    OPENAI_MODEL: str = "gpt-4o-mini"
    GEMINI_API_KEY: str | None = None
    GEMINI_MODEL: str = "gemini-2.0-flash"


@lru_cache
def get_settings() -> Settings:
    return Settings()
