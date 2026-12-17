from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Aplikasi
    app_name: str = "AlwaysToUs Shopee Autopilot"
    app_env: str = "sandbox"
    debug: bool = True
    public_base_url: str = "https://localhost:8000"
    local_host: str = "127.0.0.1"
    local_port: int = Field(default=8000, ge=1, le=65535)

    # Shopee Open Platform
    shopee_host: str = "https://openplatform.sandbox.test-stable.shopee.sg"
    shopee_partner_id: int = 0
    shopee_partner_key: str = ""
    shopee_push_partner_key: str = ""
    shopee_shop_id: int = 0
    shopee_redirect_url: str = "https://localhost:8000/oauth/callback"

    # Keamanan
    token_encryption_key: str = ""
    admin_api_key: str = ""

    # Database & Redis
    database_url: str = "sqlite+aiosqlite:///./data/alwaystous.db"
    redis_url: str = "redis://localhost:6379/0"
    use_redis_queue: bool = False

    # Telegram Bot
    telegram_bot_token: str = ""
    telegram_admin_chat_id: str = ""

    # Pengaturan Autopilot & Proteksi Margin
    auto_boost_item_ids: str = ""
    low_stock_threshold: int = Field(default=3, ge=0)
    min_safe_margin_pct: float = Field(default=15.0, ge=0.0, le=95.0)
    cold_shop_hours: int = Field(default=36, ge=1)
    reactive_promo_auto_activate: bool = False
    reactive_promo_default_discount_pct: float = Field(default=10.0, ge=1.0, le=50.0)
    reactive_promo_min_basket_idr: int = Field(default=50000, ge=0)
    reactive_promo_duration_hours: int = Field(default=4, ge=1, le=72)

    # Pengaturan Otomatisasi Upload Produk Baru
    default_product_category_id: int = Field(default=0, ge=0)
    default_product_status: str = "UNLIST"
    default_logistic_ids: str = ""
    product_templates_path: str = "config/product_templates.json"

    @property
    def default_logistic_id_list(self) -> list[int]:
        if not self.default_logistic_ids.strip():
            return []
        return [
            int(tok.strip())
            for tok in self.default_logistic_ids.split(",")
            if tok.strip().isdigit()
        ]

    @property
    def boost_item_id_list(self) -> list[int]:
        if not self.auto_boost_item_ids.strip():
            return []
        result: list[int] = []
        for raw in self.auto_boost_item_ids.split(","):
            token = raw.strip()
            if token.isdigit():
                result.append(int(token))
        return result

    @property
    def effective_push_partner_key(self) -> str:
        return self.shopee_push_partner_key.strip() or self.shopee_partner_key

    @property
    def webhook_callback_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}/webhooks/shopee"

    def ensure_local_data_dir(self) -> None:
        if self.database_url.startswith("sqlite") and ":memory:" not in self.database_url:
            data_dir = PROJECT_ROOT / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            if self.database_url == "sqlite+aiosqlite:///./data/alwaystous.db":
                self.database_url = f"sqlite+aiosqlite:///{data_dir / 'alwaystous.db'}"


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_local_data_dir()
    return settings
