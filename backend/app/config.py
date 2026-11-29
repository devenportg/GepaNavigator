from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    app_name: str = "GepaNavigator"
    database_url: str = "sqlite:///./gepa.db"
    jwt_secret: str = Field(
        default="local-development-only-secret-change-before-deployment-2026",
        min_length=32,
    )
    jwt_expire_minutes: int = 480
    integration_key: str = Field(
        default="local-integration-key-change-before-deployment-2026",
        min_length=32,
    )
    seed_demo: bool = False

    # Disabled by default: YandexGPT receives only explicitly entered, synthetic draft context.
    yandexgpt_enabled: bool = False
    yandexgpt_api_key: SecretStr | None = Field(default=None, repr=False)
    yandexgpt_folder_id: str | None = None
    yandexgpt_model_uri: str | None = Field(default=None, max_length=250)
    yandexgpt_model_version: str = Field(
        default="latest", min_length=1, max_length=30, pattern=r"^[A-Za-z0-9._-]+$"
    )
    yandexgpt_timeout_seconds: int = Field(default=30, ge=1, le=120)
    yandexgpt_max_tokens: int = Field(default=1200, ge=64, le=4096)
    yandexgpt_temperature: float = Field(default=0.2, ge=0.0, le=1.0)

    # E-mail notifications over SMTP. Disabled by default; messages stay in the queue.
    smtp_enabled: bool = False
    smtp_host: str = Field(default="localhost", max_length=200)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_user: str = Field(default="", max_length=200)
    smtp_password: SecretStr | None = Field(default=None, repr=False)
    smtp_starttls: bool = True
    smtp_use_ssl: bool = False
    smtp_from: str = Field(default="noreply@gepa.local", max_length=200)
    smtp_timeout_seconds: int = Field(default=10, ge=1, le=60)

    @model_validator(mode="after")
    def validate_smtp_security(self):
        if self.smtp_use_ssl and self.smtp_starttls:
            raise ValueError("Выберите один режим SMTP: STARTTLS или SSL")
        return self


settings = Settings()
