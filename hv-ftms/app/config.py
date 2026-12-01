from decimal import Decimal
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables (or a local .env file).

    Secrets (SECRET_KEY, database password) must never be committed or logged.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- database ---
    database_url: str = "postgresql+psycopg2://ledger:ledger@localhost:5432/ledger"
    db_pool_size: int = 20
    db_max_overflow: int = 20
    # READ COMMITTED + row locks by default. SERIALIZABLE also works: the retry
    # logic in ledger.run_with_retries re-runs transactions on serialization failures.
    db_isolation_level: str = "READ COMMITTED"
    threadpool_size: int = 80

    # --- messaging ---
    bus_backend: str = "kafka"  # kafka | memory | none
    kafka_bootstrap: str = "localhost:9092"
    kafka_topic: str = "ledger.events"
    kafka_group: str = "ledger-workers"
    kafka_partitions: int = 6
    outbox_batch_size: int = 200
    outbox_poll_seconds: float = 0.5
    consumer_max_attempts: int = 3

    # --- security ---
    secret_key: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 60
    bcrypt_rounds: int = 12

    # --- business rules (single simulated currency, per synopsis section 5.6) ---
    currency: str = "INR"
    opening_balance: Decimal = Decimal("10000.00")
    max_transfer_amount: Decimal = Decimal("1000000.00")
    max_retries: int = 5

    # --- misc ---
    auto_create_tables: bool = False  # dev/test convenience; production uses Alembic
    admin_username: str = "admin"
    admin_password: str = "Admin@12345"
    seed_products: bool = True  # fill an empty catalogue with demo products at startup
    product_cache_seconds: float = 3.0

    # --- AI ---
    ai_enabled: bool = True
    ai_model_dir: str = "models"           # trained models are saved here (joblib) and reloaded on restart
    ai_fraud_scoring: bool = True          # score every completed payment in the background
    ai_utc_offset_minutes: int = 330       # local time used for the time-of-day feature (330 = India, UTC+05:30)


@lru_cache
def get_settings() -> Settings:
    return Settings()
