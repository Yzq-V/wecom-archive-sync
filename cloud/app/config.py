"""云端配置：全部通过环境变量（.env）读取，不包含任何硬编码密钥。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _project_root() -> Path:
    # cloud/app/config.py -> 仓库根目录
    return Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ENV_FILE", str(_project_root() / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "sqlite:///./data/wecom_cloud.db"
    cloud_host: str = "0.0.0.0"
    cloud_port: int = 8000
    cloud_public_url: str = "http://127.0.0.1:8000"
    media_dir: str = "./data/media"

    sdk_path: str = "/opt/WeWorkFinanceSdk/libWeWorkFinanceSdk_C.so"
    private_key_path: str = "/opt/wecom_cloud/private_key.pem"

    register_token: str = ""
    public_api_key: str = ""
    admin_token: str = ""

    scheduler_enabled: bool = True
    pull_interval_seconds: int = 60
    pull_batch_size: int = 100
    allow_reregister_secret_check: bool = True

    cors_origins: str = "*"

    # 签名时间窗（秒），用于 HMAC 鉴权防重放
    signature_ttl_seconds: int = 300

    def cors_origin_list(self) -> list[str]:
        raw = (self.cors_origins or "*").strip()
        if raw == "*":
            return ["*"]
        return [x.strip() for x in raw.split(",") if x.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
