"""运维接口：企业微信凭据校验、客户端列表、手动触发拉取。

全部要求请求头 `X-Admin-Token`（由 ADMIN_TOKEN 配置，未配置时接口关闭）。
"""

from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .config import get_settings
from .connection_manager import manager
from .database import get_db
from .models import AdminAudit, Client
from .pull_worker import run_once
from .security import check_static_token

log = logging.getLogger("wecom.admin")
router = APIRouter(prefix="/api/admin", tags=["admin"])


def require_admin(x_admin_token: str | None = Header(None, alias="X-Admin-Token")) -> None:
    expected = get_settings().admin_token
    if not expected:
        raise HTTPException(status_code=503, detail="Admin API disabled: ADMIN_TOKEN is not configured")
    if not check_static_token(x_admin_token, expected):
        raise HTTPException(status_code=401, detail="Invalid admin token")


class VerifyRequest(BaseModel):
    corp_id: str
    secret: str


class PullRequest(BaseModel):
    client_id: str | None = None


@router.post("/verify", dependencies=[Depends(require_admin)])
async def verify_credentials(req: VerifyRequest) -> dict:
    """用企业微信 gettoken 接口校验 corp_id / secret 是否有效。"""
    url = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, params={"corpid": req.corp_id, "corpsecret": req.secret})
            data = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"wecom api error: {exc}") from exc
    return {"valid": data.get("errcode") == 0, "errcode": data.get("errcode"), "errmsg": data.get("errmsg")}


@router.get("/clients", dependencies=[Depends(require_admin)])
def list_clients(db: Session = Depends(get_db)) -> list[dict]:
    clients = db.query(Client).order_by(Client.created_at).all()
    return [
        {
            "client_id": c.client_id,
            "corp_id": c.corp_id,
            "connected": manager.is_connected(c.client_id),
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c in clients
    ]


@router.post("/pull", dependencies=[Depends(require_admin)])
async def trigger_pull(req: PullRequest | None = None, db: Session = Depends(get_db)) -> dict:
    """手动触发一次拉取（在后台线程执行，避免阻塞事件循环）。"""
    results = await asyncio.to_thread(run_once)
    if req and req.client_id:
        results = [r for r in results if r.get("client_id") == req.client_id]
    db.add(AdminAudit(action="trigger_pull", client_id=(req.client_id if req else ""), detail=f"{len(results)} clients"))
    db.commit()
    return {"results": results}
