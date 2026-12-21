"""测试公共夹具：把 cloud/app 与 box/agent 各自加入 sys.path，使用独立临时数据库。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLOUD_DIR = ROOT / "cloud"
BOX_DIR = ROOT / "box"

for p in (str(CLOUD_DIR), str(BOX_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture()
def cloud_env(tmp_path, monkeypatch):
    """独立临时 SQLite + 临时媒体目录，并重置配置缓存。"""
    from app import config as cloud_config
    from app import database as cloud_db

    db_path = tmp_path / "cloud.db"
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("MEDIA_DIR", str(media_dir))
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("PUBLIC_API_KEY", "test-public-key")
    monkeypatch.setenv("REGISTER_TOKEN", "test-register-token")
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin-token")
    cloud_config.reset_settings_cache()

    engine = cloud_db.build_engine(f"sqlite:///{db_path}")
    cloud_db.Base.metadata.create_all(engine)
    monkeypatch.setattr(cloud_db, "engine", engine)
    monkeypatch.setattr(cloud_db, "SessionLocal", cloud_db.sessionmaker(bind=engine, autoflush=False, autocommit=False))

    # main.py 在 import 时绑定了 SessionLocal，这里同步替换
    import app.main as cloud_main
    monkeypatch.setattr(cloud_main, "SessionLocal", cloud_db.SessionLocal)

    yield {"db_path": db_path, "media_dir": media_dir, "engine": engine}
    cloud_config.reset_settings_cache()
    engine.dispose()


@pytest.fixture()
def cloud_client(cloud_env):
    from fastapi.testclient import TestClient
    import app.main as cloud_main

    with TestClient(cloud_main.app) as client:
        yield client


@pytest.fixture()
def box_env(tmp_path, monkeypatch):
    """独立临时 SQLite + 临时下载目录，重置盒子配置缓存。"""
    from agent import config as box_config
    from agent import database as box_db

    db_path = tmp_path / "box.db"
    monkeypatch.setenv("BOX_DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("BOX_MEDIA_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("BOX_CLIENT_INFO_PATH", str(tmp_path / "client_info.json"))
    box_config.reset_settings_cache()

    engine = box_db.build_engine(f"sqlite:///{db_path}")
    box_db.Base.metadata.create_all(engine)
    monkeypatch.setattr(box_db, "engine", engine)
    monkeypatch.setattr(box_db, "SessionLocal", box_db.sessionmaker(bind=engine, autoflush=False, autocommit=False))

    from agent import store as box_store
    monkeypatch.setattr(box_store, "SessionLocal", box_db.SessionLocal)

    yield {"db_path": db_path, "tmp_path": tmp_path, "engine": engine}
    box_config.reset_settings_cache()
    engine.dispose()
