"""盒子入口：加载配置 → 初始化数据库 → 注册（如需要）→ 启动 WS + 轮询线程。"""

from __future__ import annotations

import logging
import threading
import time

from .config import Settings, get_settings
from .database import init_db
from .device_id import fallback_random_id, generate_device_id
from .handlers import build_asr_handler, build_query_handler
from .sdk import WeComSDK, WeComSdkError
from .ws_client import (
    BoxRuntime,
    ClientInfo,
    register_with_cloud,
    run_polling_forever,
    run_ws_forever,
)

log = logging.getLogger("wecom.box")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def ensure_client_info(settings: Settings) -> ClientInfo:
    """读取本地凭据；缺失或不完整时用硬件 ID 向云端注册并保存。"""
    info = ClientInfo.load(settings.box_client_info_path)
    if info.is_complete():
        return info
    if not settings.corp_id or not settings.secret:
        raise RuntimeError("缺少 BOX_CORP_ID / BOX_SECRET，且本地没有已注册的 client_info.json")
    device_id = generate_device_id() or fallback_random_id()
    result = register_with_cloud(
        settings.cloud_http_url, settings.register_token,
        settings.corp_id, settings.secret, client_id=device_id,
    )
    info = ClientInfo(
        client_id=str(result.get("client_id") or ""),
        auth_key=str(result.get("auth_key") or ""),
        corp_id=str(result.get("corp_id") or settings.corp_id),
        secret=settings.secret,
    )
    if not info.is_complete():
        raise RuntimeError(f"云端注册响应缺少 client_id / auth_key：{result}")
    info.save(settings.box_client_info_path)
    log.info("已向云端注册并保存凭据 client_id=%s", info.client_id)
    return info


def main() -> None:
    configure_logging()
    settings = get_settings()
    init_db()

    try:
        sdk = WeComSDK(settings.sdk_path)
    except WeComSdkError as exc:
        log.error("%s", exc)
        raise SystemExit(1) from exc

    info = ensure_client_info(settings)
    query_handler = build_query_handler(settings)
    asr_handler = build_asr_handler(settings)

    runtime = BoxRuntime(
        settings=settings,
        query_handler=query_handler,
        asr_handler=asr_handler,
        client_id=info.client_id,
        auth_key=info.auth_key,
    )

    stop_event = threading.Event()
    ws_thread = threading.Thread(
        target=run_ws_forever, args=(runtime, stop_event),
        kwargs={"heartbeat_seconds": settings.box_ws_heartbeat_seconds},
        name="ws", daemon=True,
    )
    poll_thread = threading.Thread(
        target=run_polling_forever, args=(runtime, stop_event),
        name="poll", daemon=True,
    )
    ws_thread.start()
    poll_thread.start()
    log.info("盒子已启动 client_id=%s query_handler=%s asr_handler=%s",
             info.client_id, settings.box_query_handler, settings.box_asr_handler)
    try:
        while ws_thread.is_alive() or poll_thread.is_alive():
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("收到中断，正在退出")
    finally:
        stop_event.set()
        ws_thread.join(timeout=5)
        poll_thread.join(timeout=5)


if __name__ == "__main__":
    main()
