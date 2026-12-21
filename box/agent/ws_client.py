"""盒子侧运行时：注册、WebSocket 长连接、HTTP 轮询兜底、消息落库与插件分发。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import requests

from . import store
from .config import Settings
from .handlers import AsrHandler, QueryHandler, build_asr_handler, build_query_handler

log = logging.getLogger("wecom.box.ws")

# 仅用 websockets 同步客户端，避免再引入 websocket-client
try:  # pragma: no cover - 运行环境已安装
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect as _ws_connect
except Exception:  # noqa: BLE001
    _ws_connect = None  # type: ignore[assignment]
    ConnectionClosed = Exception  # type: ignore[misc,assignment]


# ============================================================
# 客户端凭据
# ============================================================
class ClientInfo:
    def __init__(self, client_id: str = "", auth_key: str = "", corp_id: str = "", secret: str = ""):
        self.client_id = client_id
        self.auth_key = auth_key
        self.corp_id = corp_id
        self.secret = secret

    def is_complete(self) -> bool:
        return bool(self.client_id and self.auth_key)

    def to_dict(self) -> dict[str, str]:
        return {
            "client_id": self.client_id,
            "auth_key": self.auth_key,
            "corp_id": self.corp_id,
            "secret": self.secret,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClientInfo":
        return cls(
            client_id=str(data.get("client_id") or ""),
            auth_key=str(data.get("auth_key") or ""),
            corp_id=str(data.get("corp_id") or ""),
            secret=str(data.get("secret") or ""),
        )

    @classmethod
    def load(cls, path: str | Path) -> "ClientInfo":
        p = Path(path)
        if not p.is_file():
            return cls()
        try:
            return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            log.warning("读取 %s 失败，将重新注册", path)
            return cls()

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)


# ============================================================
# 签名与注册
# ============================================================
def hmac_sha256_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def auth_headers(client_id: str, auth_key: str, method: str, path: str,
                 query: str = "", timestamp: int | None = None) -> dict[str, str]:
    """生成云端 HTTP 接口鉴权头（与 cloud/app/security.py 的签名规则一致）。"""
    ts = int(timestamp if timestamp is not None else time.time())
    string_to_sign = f"{method.upper()}|{path}|{query or ''}|{ts}"
    return {
        "X-Client-Id": client_id,
        "X-Timestamp": str(ts),
        "X-Signature": hmac_sha256_hex(auth_key, string_to_sign),
    }


def ws_auth_payload(client_id: str, auth_key: str, timestamp: int | None = None) -> dict[str, Any]:
    ts = int(timestamp if timestamp is not None else time.time())
    return {
        "type": "auth",
        "client_id": client_id,
        "timestamp": ts,
        "signature": hmac_sha256_hex(auth_key, f"{client_id}{ts}"),
    }


def register_with_cloud(
    http_url: str,
    register_token: str,
    corp_id: str,
    secret: str,
    client_id: str | None = None,
    timeout: float = 10.0,
    http_session: Any = None,
) -> dict[str, Any]:
    """向云端注册，返回 {"client_id", "auth_key", "corp_id"}。"""
    session = http_session or requests
    payload: dict[str, Any] = {"corp_id": corp_id, "secret": secret}
    if client_id:
        payload["client_id"] = client_id
    resp = session.post(
        f"{http_url.rstrip('/')}/register",
        json=payload,
        headers={"X-Register-Token": register_token},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


# ============================================================
# 消息解析工具
# ============================================================
def extract_content(msgtype: str, plain: dict[str, Any]) -> str:
    """从解密后的会话存档 JSON 中提取可读文本（与原 wecom_client 逻辑一致）。"""
    if msgtype == "text":
        return str((plain.get("text") or {}).get("content") or "")
    if msgtype == "file":
        return str((plain.get("file") or {}).get("filename") or "")
    if msgtype == "voice":
        return str((plain.get("voice") or {}).get("text") or "")
    if msgtype == "mixed":
        parts: list[str] = []
        for item in (plain.get("mixed") or {}).get("item") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append(str((item.get("text") or {}).get("content") or ""))
        return "\n".join(p for p in parts if p)
    if msgtype in ("image", "video", "emotion", "file"):
        return ""
    return json.dumps(plain, ensure_ascii=False)


def extract_media_info(msgtype: str, plain: dict[str, Any]) -> tuple[str, str]:
    """返回 (sdkfileid, filename)。"""
    node = plain.get(msgtype) if isinstance(plain.get(msgtype), dict) else {}
    sdkfileid = str(node.get("sdkfileid") or "")
    filename = str(node.get("filename") or "")
    return sdkfileid, filename


def parse_plain_text(text: str | None) -> dict[str, Any]:
    if not text:
        return {}
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


# ============================================================
# 运行时
# ============================================================
class BoxRuntime:
    def __init__(
        self,
        settings: Settings,
        query_handler: QueryHandler | None = None,
        asr_handler: AsrHandler | None = None,
        client_id: str = "",
        auth_key: str = "",
        http_session: Any = None,
        store_module: Any = None,
    ):
        self.settings = settings
        self.query_handler = query_handler or build_query_handler(settings)
        self.asr_handler = asr_handler or build_asr_handler(settings)
        self.client_id = client_id
        self.auth_key = auth_key
        self.http = http_session or requests
        self.store = store_module or store

        self.ws: Any = None
        self.authenticated = False
        self.last_polled_id = 0
        self._send_lock = threading.Lock()

    # ---- WebSocket 发送 ----
    def send(self, payload: dict[str, Any]) -> bool:
        ws = self.ws
        if ws is None:
            return False
        try:
            with self._send_lock:
                ws.send(json.dumps(payload, ensure_ascii=False))
            return True
        except Exception:  # noqa: BLE001
            log.warning("WebSocket 发送失败 type=%s", payload.get("type"), exc_info=True)
            return False

    # ---- 消息落库 ----
    def handle_message(self, data: dict[str, Any]) -> bool:
        """处理一条来自云端的消息记录（/raw_messages 或 WS 推送的 message）。"""
        msg_id = str(data.get("msg_id") or "")
        if not msg_id:
            return False
        plain = parse_plain_text(data.get("plain_text"))
        msgtype = str(data.get("msgtype") or plain.get("msgtype") or "unknown")
        chat_id = str(data.get("chat_id") or plain.get("roomid") or plain.get("chatid") or "")
        sender = str(data.get("sender") or plain.get("from") or "")
        create_time = int(data.get("create_time") or plain.get("msgtime") or 0)
        project_id = str(data.get("project_id") or "")
        content = extract_content(msgtype, plain)
        sdkfileid, filename = extract_media_info(msgtype, plain)

        if chat_id:
            try:
                self.store.get_or_create_group(chat_id, chat_id, create_time, project_id)
            except Exception:  # noqa: BLE001
                log.warning("写入群记录失败 chat_id=%s", chat_id, exc_info=True)

        saved = self.store.save_message(
            msg_id=msg_id, chat_id=chat_id, sender=sender, msg_type=msgtype,
            content=content, create_time=create_time, sdkfileid=sdkfileid,
            raw_data=plain or data, project_id=project_id, filename=filename,
        )
        if saved:
            media_url = data.get("media_url")
            if media_url:
                self._download_media(msg_id, msgtype, str(media_url), filename)
        return bool(saved)

    def _download_media(self, msg_id: str, msgtype: str, media_url: str, filename: str = "") -> None:
        """从云端 /media 下载媒体到本地（可选能力，失败只记日志不影响落库）。"""
        try:
            ext = Path(filename).suffix.lstrip(".") if filename else ""
            if not ext:
                ext = {"image": "jpg", "file": "bin", "video": "mp4", "voice": "amr"}.get(msgtype, "bin")
            target = Path(self.settings.box_media_dir) / f"{msg_id}.{ext}"
            target.parent.mkdir(parents=True, exist_ok=True)
            path = media_url if media_url.startswith("http") else f"{self.settings.cloud_http_url.rstrip('/')}{media_url}"
            if media_url.startswith("http"):
                sign_path, sign_query = media_url, ""
            else:
                sign_path, sign_query = media_url.split("?", 1) if "?" in media_url else (media_url, "")
            headers = auth_headers(self.client_id, self.auth_key, "GET", sign_path, sign_query)
            resp = self.http.get(path, headers=headers, timeout=60, stream=True)
            resp.raise_for_status()
            with open(target, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
            self.store.update_message_file_path(msg_id, str(target))
        except Exception:  # noqa: BLE001
            log.warning("下载媒体失败 msg_id=%s url=%s", msg_id, media_url, exc_info=True)

    # ---- 查询 / 语音 / 项目列表 ----
    def handle_query(self, data: dict[str, Any]) -> threading.Thread:
        request_id = data.get("id")
        project_name = str(data.get("project_name") or "")
        question = str(data.get("question") or "")

        def _run() -> None:
            try:
                for chunk in self.query_handler.stream(project_name, question):
                    if chunk:
                        self.send({"type": "query_chunk", "id": request_id, "content": chunk})
                self.send({"type": "query_done", "id": request_id, "answer": ""})
            except Exception as exc:  # noqa: BLE001
                log.warning("查询处理失败 id=%s", request_id, exc_info=True)
                self.send({"type": "query_response", "id": request_id, "answer": "", "error": str(exc)})

        thread = threading.Thread(target=_run, name=f"query-{request_id}", daemon=True)
        thread.start()
        return thread

    def handle_asr(self, data: dict[str, Any]) -> threading.Thread:
        request_id = data.get("id")
        audio_b64 = str(data.get("audio") or "")
        audio_format = str(data.get("format") or "wav")

        def _run() -> None:
            try:
                audio = base64.b64decode(audio_b64)
                text = self.asr_handler.transcribe(audio, audio_format)
                self.send({"type": "asr_response", "id": request_id, "success": True, "text": text})
            except Exception as exc:  # noqa: BLE001
                log.warning("ASR 处理失败 id=%s", request_id, exc_info=True)
                self.send({"type": "asr_response", "id": request_id, "success": False, "error": str(exc)})

        thread = threading.Thread(target=_run, name=f"asr-{request_id}", daemon=True)
        thread.start()
        return thread

    def list_projects(self) -> list[dict[str, str]]:
        raw = (self.settings.box_projects or "").strip()
        if raw:
            result: list[dict[str, str]] = []
            for item in raw.split(","):
                item = item.strip()
                if not item:
                    continue
                if ":" in item:
                    pid, name = item.split(":", 1)
                    result.append({"id": pid.strip(), "name": name.strip() or pid.strip()})
                else:
                    result.append({"id": item, "name": item})
            return result
        try:
            return self.store.list_projects()
        except Exception:  # noqa: BLE001
            log.warning("读取本地项目列表失败", exc_info=True)
            return []

    def handle_get_projects(self, data: dict[str, Any]) -> None:
        self.send({"type": "projects_response", "id": data.get("id"), "projects": self.list_projects()})

    # ---- 分发 ----
    def dispatch(self, message: dict[str, Any]) -> None:
        msg_type = message.get("type")
        if msg_type == "auth_ok":
            self.authenticated = True
            log.info("WebSocket 鉴权成功 client_id=%s", self.client_id)
        elif msg_type == "query":
            self.handle_query(message)
        elif msg_type == "asr_request":
            self.handle_asr(message)
        elif msg_type == "get_projects":
            self.handle_get_projects(message)
        elif msg_type == "ping":
            self.send({"type": "pong", "timestamp": int(time.time())})
        elif msg_type == "message":
            payload = message.get("data") if isinstance(message.get("data"), dict) else message
            self.handle_message(payload)  # type: ignore[arg-type]
        else:
            log.debug("忽略未知消息类型：%s", msg_type)


# ============================================================
# WebSocket 长连接循环
# ============================================================
def run_ws_forever(
    runtime: BoxRuntime,
    stop_event: threading.Event,
    heartbeat_seconds: int = 30,
    connect_fn: Any = None,
) -> None:
    connect = connect_fn or _ws_connect
    if connect is None:
        raise RuntimeError("缺少 websockets 依赖，请 pip install websockets")
    url = f"{runtime.settings.ws_base_url()}/ws/{runtime.client_id}"
    backoff = 1
    while not stop_event.is_set():
        try:
            with connect(url, open_timeout=10, ping_interval=heartbeat_seconds,
                         ping_timeout=max(heartbeat_seconds, 10), max_size=None) as ws:
                runtime.ws = ws
                runtime.authenticated = False
                ws.send(json.dumps(ws_auth_payload(runtime.client_id, runtime.auth_key), ensure_ascii=False))
                while not stop_event.is_set():
                    try:
                        raw = ws.recv(timeout=1.0)
                    except TimeoutError:
                        continue
                    if not raw:
                        continue
                    try:
                        message = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(message, dict):
                        runtime.dispatch(message)
                backoff = 1
        except ConnectionClosed:
            log.info("WebSocket 连接关闭，准备重连")
        except Exception as exc:  # noqa: BLE001
            log.warning("WebSocket 异常：%s", exc)
        finally:
            runtime.ws = None
            runtime.authenticated = False
        if stop_event.wait(backoff):
            break
        backoff = min(backoff * 2, 30)


# ============================================================
# HTTP 轮询兜底（WebSocket 不可用时也能同步消息）
# ============================================================
def poll_once(runtime: BoxRuntime, limit: int | None = None, http_session: Any = None) -> int:
    session = http_session or runtime.http
    path = f"/api/{runtime.client_id}/raw_messages"
    query = f"after_id={runtime.last_polled_id}&limit={limit or runtime.settings.box_poll_limit}"
    headers = auth_headers(runtime.client_id, runtime.auth_key, "GET", path, query)
    resp = session.get(
        f"{runtime.settings.cloud_http_url.rstrip('/')}{path}?{query}",
        headers=headers, timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    count = 0
    last_id = runtime.last_polled_id
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        runtime.handle_message(row)
        try:
            last_id = max(last_id, int(row.get("id") or 0))
        except (TypeError, ValueError):
            pass
        count += 1
    runtime.last_polled_id = last_id
    return count


def run_polling_forever(runtime: BoxRuntime, stop_event: threading.Event, interval: int | None = None) -> None:
    wait_seconds = max(5, int(interval or runtime.settings.box_poll_interval_seconds))
    while not stop_event.is_set():
        try:
            poll_once(runtime)
        except Exception as exc:  # noqa: BLE001
            log.warning("轮询失败：%s", exc)
        if stop_event.wait(wait_seconds):
            break
