"""盒子配置（全部来自环境变量 / box/.env）。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _repo_root() -> Path:
    # box/agent/config.py -> 仓库根目录（与云端共用同一份 .env）
    return Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ENV_FILE", str(_repo_root() / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    cloud_http_url: str = "http://127.0.0.1:8000"
    cloud_ws_url: str = ""

    register_token: str = ""
    corp_id: str = ""
    secret: str = ""
    sdk_path: str = "/opt/WeWorkFinanceSdk/libWeWorkFinanceSdk_C.so"
    private_key_path: str = "/opt/wecom_cloud/private_key.pem"

    box_database_url: str = "sqlite:///./box_data/box.db"
    box_media_dir: str = "./box_data/downloads"
    box_client_info_path: str = "./box_data/client_info.json"
    box_poll_interval_seconds: int = 60
    box_poll_limit: int = 50
    box_ws_heartbeat_seconds: int = 30

    # 可插拔处理器
    box_query_handler: str = "echo"  # echo | http | openai
    box_query_http_url: str = ""
    box_query_http_token: str = ""
    box_query_openai_base_url: str = ""
    box_query_openai_api_key: str = ""
    box_query_openai_model: str = ""

    box_asr_handler: str = "none"  # none | http
    box_asr_http_url: str = ""
    box_asr_http_token: str = ""

    # 可选：声明盒子可提供的项目列表（逗号分隔）；留空时使用本地群绑定里出现过的项目
    box_projects: str = ""

    def ws_base_url(self) -> str:
        if self.cloud_ws_url:
            return self.cloud_ws_url.rstrip("/")
        base = self.cloud_http_url.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://"):]
        if base.startswith("http://"):
            return "ws://" + base[len("http://"):]
        return base


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
