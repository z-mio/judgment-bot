from pathlib import Path
from typing import Any
from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class BotSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_id: int
    api_hash: str
    bot_token: str
    bot_proxy: str | None = Field(
        default=None, validation_alias=AliasChoices("BOT_PROXY", "PROXY")
    )
    debug: bool = Field(default=False)
    redis_host: str = Field(default="localhost")
    redis_port: int = Field(default=6379)
    redis_password: str | None = Field(default=None)
    turnstile_site_key: str | None = Field(default=None)
    turnstile_secret_key: str | None = Field(default=None)
    turnstile_hostname: str | None = Field(default=None)
    verify_web_host: str = Field(default="0.0.0.0")
    verify_web_port: int = Field(default=8080)
    risk_api_url: str | None = Field(default=None)
    risk_bot_id: str = Field(default="judgment-bot")
    risk_key_version: str = Field(default="v1")
    risk_api_secret: str | None = Field(default=None)
    risk_mode: str = Field(default="off")

    def model_post_init(self, __context: Any) -> None:
        """模型初始化后的操作"""
        self.sessions_path.mkdir(parents=True, exist_ok=True)

    @property
    def turnstile_enabled(self) -> bool:
        return bool(self.turnstile_site_key and self.turnstile_secret_key)

    @property
    def sessions_path(self) -> Path:
        return Path("sessions")

    @property
    def bot_session_name(self) -> str:
        return f"bot_{self.bot_token.split(':')[0]}"

    @field_validator("risk_mode")
    @classmethod
    def validate_risk_mode(cls, v: str) -> str:
        mode = v.strip().lower()
        if mode not in {"off", "shadow", "challenge_only", "enforce"}:
            raise ValueError("RISK_MODE must be off, shadow, challenge_only or enforce")
        return mode

    @field_validator(
        "redis_password",
        "bot_proxy",
        "turnstile_site_key",
        "turnstile_secret_key",
        "turnstile_hostname",
        "risk_api_url",
        "risk_api_secret",
        mode="before",
    )
    @classmethod
    def empty_string_to_none(cls, v: str | None = None) -> str | None:
        return v or None


bs = BotSettings()  # type: ignore
