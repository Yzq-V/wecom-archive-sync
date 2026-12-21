"""云端 API 入口（FastAPI）。

主要接口：
  - POST /register                         盒子注册（X-Register-Token）
  - WS   /ws/{client_id}                   盒子长连接（首条 auth 消息 HMAC 鉴权）
  - /api/public/*                          内部调用方（服务号等）使用，X-Api-Key 鉴权
  - /api/{client_id}/*                     盒子管理项目 / 群绑定 / 消息，HMAC 鉴权
  - /media/{client_id}/{msg_id}            媒体下载，HMAC 鉴权
  - /api/admin/*                           运维接口，X-Admin-Token 鉴权
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from .admin import router as admin_router
from .config import get_settings
from .connection_manager import manager
from .database import SessionLocal, get_db, init_db
from .models import Client, ClientProject, GroupProjectMap, MediaFile, RawMessage, SeqControl
from .security import check_static_token, new_token, safe_equal, verify_request, verify_ws_auth
from .scheduler import start_scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wecom.cloud")

settings = get_settings()
init_db()

_scheduler = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler
    init_db()
    if settings.scheduler_enabled:
        try:
            _scheduler = start_scheduler()
        except Exception:  # noqa: BLE001
            log.exception("调度器启动失败（不影响 API 服务）")
    yield
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            pass


app = FastAPI(title="WeCom Archive Sync Cloud", version="1.0.0", lifespan=lifespan)

_origins = settings.cors_origin_list()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=("*" not in _origins),
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(admin_router)


# ============================================================
# 鉴权依赖
# ============================================================
def require_register_token(x_register_token: str | None = Header(None, alias="X-Register-Token")) -> None:
    expected = get_settings().register_token
    if not expected:
        raise HTTPException(status_code=503, detail="Register disabled: REGISTER_TOKEN is not configured")
    if not check_static_token(x_register_token, expected):
        raise HTTPException(status_code=403, detail="Invalid register token")


def require_public_key(x_api_key: str | None = Header(None, alias="X-Api-Key")) -> None:
    expected = get_settings().public_api_key
    if not expected:
        raise HTTPException(status_code=503, detail="Public API disabled: PUBLIC_API_KEY is not configured")
    if not check_static_token(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid API key")


def get_authenticated_client(request: Request, db: Session = Depends(get_db)) -> Client:
    """校验 X-Client-Id / X-Timestamp / X-Signature（HMAC-SHA256）。"""
    client_id = request.headers.get("X-Client-Id")
    timestamp = request.headers.get("X-Timestamp")
    signature = request.headers.get("X-Signature")
    if not all([client_id, timestamp, signature]):
        raise HTTPException(status_code=401, detail="Missing auth headers: X-Client-Id, X-Timestamp, X-Signature")
    client = db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=401, detail="Unknown client")
    if not verify_request(
        client.auth_key, request.method, request.url.path, request.url.query,
        timestamp, signature, ttl_seconds=get_settings().signature_ttl_seconds,
    ):
        raise HTTPException(status_code=401, detail="Invalid signature or expired timestamp")
    return client


def _assert_same_client(client: Client, client_id: str) -> None:
    if client.client_id != client_id:
        raise HTTPException(status_code=403, detail="Client mismatch")


# ============================================================
# 请求模型
# ============================================================
class RegisterRequest(BaseModel):
    corp_id: str = Field(min_length=1, max_length=64)
    secret: str = Field(min_length=1, max_length=128)
    client_id: str | None = Field(default=None, max_length=64)


class ProjectIn(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    project_name: str = Field(min_length=1, max_length=128)


class BindGroupIn(BaseModel):
    chat_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=64)


class QueryIn(BaseModel):
    client_id: str
    project_name: str = ""
    question: str = Field(min_length=1)


class TranscribeIn(BaseModel):
    client_id: str
    audio: str = Field(min_length=1, description="base64 编码的音频")
    format: str = "wav"


# ============================================================
# 基础接口
# ============================================================
@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "connected_clients": len(manager.connected_clients())}


@app.post("/register", dependencies=[Depends(require_register_token)])
def register(req: RegisterRequest, db: Session = Depends(get_db)) -> dict:
    """盒子注册：首次创建 client 并返回 auth_key；同一 corp 再次注册返回同一凭据。"""
    cfg = get_settings()
    corp_id = req.corp_id.strip()
    secret = req.secret.strip()
    existing = db.query(Client).filter(Client.corp_id == corp_id).first()
    if existing is not None:
        if cfg.allow_reregister_secret_check and not safe_equal(existing.secret, secret):
            raise HTTPException(status_code=403, detail="corp_id already registered with a different secret")
        if req.client_id and req.client_id != existing.client_id:
            old_id = existing.client_id
            new_id = req.client_id
            if db.get(Client, new_id) is not None:
                raise HTTPException(status_code=409, detail="client_id already in use")
            for model in (ClientProject, GroupProjectMap, RawMessage, MediaFile):
                db.query(model).filter(model.client_id == old_id).update({"client_id": new_id})
            existing.client_id = new_id
            db.commit()
        return {"client_id": existing.client_id, "auth_key": existing.auth_key, "corp_id": existing.corp_id}

    client_id = (req.client_id or uuid.uuid4().hex).strip()
    if db.get(Client, client_id) is not None:
        raise HTTPException(status_code=409, detail="client_id already in use")
    auth_key = new_token(32)
    db.add(Client(client_id=client_id, corp_id=corp_id, secret=secret, auth_key=auth_key))
    if db.get(SeqControl, corp_id) is None:
        db.add(SeqControl(corp_id=corp_id, seq=0))
    db.commit()
    return {"client_id": client_id, "auth_key": auth_key, "corp_id": corp_id}


# ============================================================
# WebSocket：盒子长连接
# ============================================================
@app.websocket("/ws/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str) -> None:
    db = SessionLocal()
    try:
        client = db.get(Client, client_id)
    finally:
        db.close()
    if client is None:
        await websocket.close(code=4001, reason="unknown client")
        return

    await websocket.accept()
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
    except asyncio.TimeoutError:
        await websocket.close(code=4003, reason="auth timeout")
        return
    except WebSocketDisconnect:
        return

    try:
        auth_msg = json.loads(raw)
    except json.JSONDecodeError:
        auth_msg = None
    if not isinstance(auth_msg, dict) or auth_msg.get("type") != "auth" \
            or auth_msg.get("client_id") != client_id \
            or not verify_ws_auth(client.auth_key, client_id, auth_msg.get("timestamp"),
                                  auth_msg.get("signature"), settings.signature_ttl_seconds):
        await websocket.close(code=4003, reason="auth failed")
        return

    await manager.register(client_id, websocket)
    try:
        await websocket.send_json({"type": "auth_ok"})
        while True:
            raw = await websocket.receive_text()
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict):
                await manager.handle_incoming(client_id, message)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        log.exception("WebSocket 处理异常 client=%s", client_id)
    finally:
        manager.unregister(client_id, websocket)


# ============================================================
# 对外服务接口（服务号 / 其它内部调用方）
# ============================================================
@app.get("/api/public/projects", dependencies=[Depends(require_public_key)])
async def public_projects(client_id: str = Query(...)) -> dict:
    if not manager.is_connected(client_id):
        return {"connected": False, "projects": []}
    try:
        projects = await manager.get_projects(client_id, timeout=5.0)
    except Exception as exc:  # noqa: BLE001
        return {"connected": True, "projects": [], "error": str(exc)}
    return {"connected": True, "projects": projects}


@app.get("/api/public/client_lookup", dependencies=[Depends(require_public_key)])
def public_client_lookup(
    client_id: str | None = Query(None),
    box_uuid: str | None = Query(None),
    corp_id: str | None = Query(None),
    db: Session = Depends(get_db),
) -> dict:
    key = client_id or box_uuid
    client = None
    if key:
        client = db.get(Client, key)
    if client is None and corp_id:
        client = db.query(Client).filter(Client.corp_id == corp_id).first()
    if client is None:
        return {"client_id": None, "corp_id": None, "connected": False}
    return {
        "client_id": client.client_id,
        "corp_id": client.corp_id,
        "connected": manager.is_connected(client.client_id),
    }


async def _collect_answer(client_id: str, project_name: str, question: str, timeout: float = 90.0) -> dict:
    chunks: list[str] = []
    answer = ""
    async for item in manager.stream_query(client_id, project_name, question, timeout=timeout):
        event = item.get("event")
        if event == "chunk":
            chunks.append(item.get("content", ""))
        elif event == "done":
            answer = item.get("full_answer") or "".join(chunks)
            return {"answer": answer}
        elif event == "error":
            return {"answer": "", "error": item.get("message", "query failed")}
    return {"answer": answer or "".join(chunks)}


@app.post("/api/public/query", dependencies=[Depends(require_public_key)])
async def public_query(req: QueryIn) -> dict:
    if not manager.is_connected(req.client_id):
        return {"answer": "", "error": "Box not connected"}
    return await _collect_answer(req.client_id, req.project_name, req.question)


@app.post("/api/public/query_stream", dependencies=[Depends(require_public_key)])
async def public_query_stream(req: QueryIn) -> StreamingResponse:
    async def gen():
        async for item in manager.stream_query(req.client_id, req.project_name, req.question):
            yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
    })


@app.post("/api/public/transcribe", dependencies=[Depends(require_public_key)])
async def public_transcribe(req: TranscribeIn) -> dict:
    if not manager.is_connected(req.client_id):
        return {"success": False, "text": "", "error": "Box not connected"}
    try:
        result = await manager.transcribe_audio(req.client_id, req.audio, req.format)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "text": "", "error": str(exc)}
    return {
        "success": bool(result.get("success")),
        "text": result.get("text", ""),
        "error": result.get("error", ""),
    }


# ============================================================
# 盒子管理接口（HMAC 鉴权）
# ============================================================
@app.get("/api/clients")
def list_own_client(client: Client = Depends(get_authenticated_client)) -> list[dict]:
    """兼容接口：只返回当前认证 client 自身的信息。"""
    return [{
        "client_id": client.client_id,
        "corp_id": client.corp_id,
        "connected": manager.is_connected(client.client_id),
    }]


@app.post("/api/{client_id}/projects")
def add_project(client_id: str, req: ProjectIn, client: Client = Depends(get_authenticated_client),
                db: Session = Depends(get_db)) -> dict:
    _assert_same_client(client, client_id)
    existing = (
        db.query(ClientProject)
        .filter(ClientProject.client_id == client_id, ClientProject.project_id == req.project_id)
        .first()
    )
    if existing:
        existing.project_name = req.project_name
    else:
        db.add(ClientProject(client_id=client_id, project_id=req.project_id, project_name=req.project_name))
    db.commit()
    return {"ok": True, "project_id": req.project_id, "project_name": req.project_name}


@app.get("/api/{client_id}/projects")
def list_projects(client_id: str, client: Client = Depends(get_authenticated_client),
                  db: Session = Depends(get_db)) -> list[dict]:
    _assert_same_client(client, client_id)
    rows = db.query(ClientProject).filter(ClientProject.client_id == client_id).order_by(ClientProject.id).all()
    return [
        {"id": r.id, "project_id": r.project_id, "project_name": r.project_name,
         "created_at": r.created_at.isoformat() if r.created_at else None}
        for r in rows
    ]


@app.post("/api/{client_id}/groups/bind")
def bind_group(client_id: str, req: BindGroupIn, client: Client = Depends(get_authenticated_client),
               db: Session = Depends(get_db)) -> dict:
    _assert_same_client(client, client_id)
    project = (
        db.query(ClientProject)
        .filter(ClientProject.client_id == client_id, ClientProject.project_id == req.project_id)
        .first()
    )
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found for this client")
    mapping = (
        db.query(GroupProjectMap)
        .filter(GroupProjectMap.client_id == client_id, GroupProjectMap.chat_id == req.chat_id)
        .first()
    )
    if mapping:
        mapping.project_id = req.project_id
    else:
        db.add(GroupProjectMap(client_id=client_id, chat_id=req.chat_id, project_id=req.project_id))
    db.commit()
    return {"ok": True, "chat_id": req.chat_id, "project_id": req.project_id}


@app.get("/api/{client_id}/groups")
def list_groups(client_id: str, project_id: str | None = None,
                client: Client = Depends(get_authenticated_client),
                db: Session = Depends(get_db)) -> list[dict]:
    _assert_same_client(client, client_id)
    q = db.query(GroupProjectMap).filter(GroupProjectMap.client_id == client_id)
    if project_id:
        q = q.filter(GroupProjectMap.project_id == project_id)
    return [
        {"id": m.id, "chat_id": m.chat_id, "project_id": m.project_id}
        for m in q.order_by(GroupProjectMap.id).all()
    ]


def _media_map(db: Session, client_id: str, msg_ids: list[str]) -> dict[str, MediaFile]:
    if not msg_ids:
        return {}
    rows = (
        db.query(MediaFile)
        .filter(MediaFile.client_id == client_id, MediaFile.msg_id.in_(msg_ids))
        .all()
    )
    return {r.msg_id: r for r in rows}


def _message_dict(row: RawMessage, media: MediaFile | None) -> dict:
    return {
        "id": row.id,
        "msg_id": row.msg_id,
        "seq": row.seq,
        "project_id": row.project_id,
        "chat_id": row.chat_id,
        "sender": row.sender,
        "create_time": row.create_time,
        "msgtype": row.msgtype,
        "plain_text": row.plain_text,
        "media_url": f"/media/{row.client_id}/{row.msg_id}" if media else None,
    }


@app.get("/api/{client_id}/messages")
def list_messages(client_id: str, project_id: str | None = None, chat_id: str | None = None,
                  limit: int = Query(100, ge=1, le=1000),
                  client: Client = Depends(get_authenticated_client),
                  db: Session = Depends(get_db)) -> list[dict]:
    _assert_same_client(client, client_id)
    q = db.query(RawMessage).filter(RawMessage.client_id == client_id)
    if project_id:
        q = q.filter(RawMessage.project_id == project_id)
    if chat_id:
        q = q.filter(RawMessage.chat_id == chat_id)
    rows = q.order_by(RawMessage.id).limit(limit).all()
    media = _media_map(db, client_id, [r.msg_id for r in rows])
    return [_message_dict(r, media.get(r.msg_id)) for r in rows]


@app.get("/api/{client_id}/raw_messages")
def list_raw_messages(client_id: str, after_id: int = Query(0, ge=0),
                      limit: int = Query(50, ge=1, le=500),
                      client: Client = Depends(get_authenticated_client),
                      db: Session = Depends(get_db)) -> list[dict]:
    """盒子轮询用：after_id>0 返回之后的消息（升序）；after_id=0 返回最新 limit 条（升序）。"""
    _assert_same_client(client, client_id)
    q = db.query(RawMessage).filter(RawMessage.client_id == client_id)
    if after_id > 0:
        rows = q.filter(RawMessage.id > after_id).order_by(RawMessage.id).limit(limit).all()
    else:
        rows = q.order_by(RawMessage.id.desc()).limit(limit).all()
        rows.reverse()
    media = _media_map(db, client_id, [r.msg_id for r in rows])
    return [_message_dict(r, media.get(r.msg_id)) for r in rows]


@app.get("/api/{client_id}/messages_since")
def list_messages_since(client_id: str, seq: int = Query(0, ge=0),
                        client: Client = Depends(get_authenticated_client),
                        db: Session = Depends(get_db)) -> list[dict]:
    _assert_same_client(client, client_id)
    rows = (
        db.query(RawMessage)
        .filter(RawMessage.client_id == client_id, RawMessage.seq > seq)
        .order_by(RawMessage.seq, RawMessage.id)
        .all()
    )
    media = _media_map(db, client_id, [r.msg_id for r in rows])
    return [_message_dict(r, media.get(r.msg_id)) for r in rows]


@app.get("/api/{client_id}/cloud_seq")
def cloud_seq(client_id: str, client: Client = Depends(get_authenticated_client),
              db: Session = Depends(get_db)) -> dict:
    _assert_same_client(client, client_id)
    row = db.get(SeqControl, client.corp_id)
    return {"client_id": client_id, "corp_id": client.corp_id, "seq": int(row.seq) if row else 0}


@app.get("/media/{client_id}/{msg_id}")
def serve_media(client_id: str, msg_id: str, client: Client = Depends(get_authenticated_client),
                db: Session = Depends(get_db)) -> FileResponse:
    _assert_same_client(client, client_id)
    media = (
        db.query(MediaFile)
        .filter(MediaFile.client_id == client_id, MediaFile.msg_id == msg_id)
        .first()
    )
    if media is None:
        raise HTTPException(status_code=404, detail="Media not found")
    root = Path(get_settings().media_dir).resolve()
    target = (root / media.relative_path).resolve()
    if root not in target.parents and target != root:
        raise HTTPException(status_code=404, detail="Media not found")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Media file missing")
    return FileResponse(str(target), filename=media.filename)
