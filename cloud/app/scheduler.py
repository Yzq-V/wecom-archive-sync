"""定时拉取调度器（APScheduler）。

每次触发用独立子进程执行 `python -m app.pull_worker`，这样 SDK 崩溃或内存泄漏不会影响
API 主进程；`max_instances=1` 防止上一次还没结束就再次触发。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler

from .config import get_settings

log = logging.getLogger("wecom.scheduler")

CLOUD_DIR = Path(__file__).resolve().parent.parent


def run_pull_worker() -> None:
    settings = get_settings()
    timeout = max(int(settings.pull_interval_seconds) * 4, 300)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "app.pull_worker"],
            cwd=str(CLOUD_DIR),
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            log.error("pull_worker 退出码 %s：%s", proc.returncode, (proc.stderr or "")[-2000:])
        else:
            log.info("pull_worker 完成：%s", (proc.stdout or "").strip()[-500:])
    except subprocess.TimeoutExpired:
        log.error("pull_worker 超时（%ss）", timeout)
    except Exception:  # noqa: BLE001
        log.exception("启动 pull_worker 失败")


def start_scheduler() -> BackgroundScheduler:
    settings = get_settings()
    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        run_pull_worker,
        "interval",
        seconds=max(int(settings.pull_interval_seconds), 10),
        id="pull_all_clients",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.start()
    log.info("拉取调度器已启动，间隔 %ss", settings.pull_interval_seconds)
    return scheduler
