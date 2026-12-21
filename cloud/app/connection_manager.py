"""WebSocket 连接管理与请求-响应关联。

盒子与云端保持一条 WebSocket 长连接。云端通过连接下发 query / asr_request / get_projects
三类请求，盒子按 `id` 回包。每个查询使用独立的 `asyncio.Queue`，避免多个请求共享
同一份结果或互相覆盖。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from uuid import uuid4

from fastapi import WebSocket

log = logging.getLogger(__name__)


@dataclass
class _QuerySession:
    client_id: str
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    chunks: list[str] = field(default_factory=list)
    done: bool = False


@dataclass
class _Pending:
    client_id: str
    future: asyncio.Future


class ConnectionManager:
    def __init__(self) -> None:
        self.active: dict[str, WebSocket] = {}
        self._queries: dict[str, _QuerySession] = {}
        self._asr: dict[str, _Pending] = {}
        self._projects: dict[str, _Pending] = {}
        self._lock = asyncio.Lock()

    # ---- 连接生命周期 ----
    async def connect(self, client_id: str, websocket: WebSocket) -> None:
        """接受一条已经通过鉴权的 WebSocket 连接并登记。"""
        await websocket.accept()
        await self.register(client_id, websocket)

    async def register(self, client_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            old = self.active.get(client_id)
            self.active[client_id] = websocket
        if old is not None and old is not websocket:
            try:
                await old.close(code=1000)
            except Exception:  # noqa: BLE001
                pass

    def unregister(self, client_id: str, websocket: WebSocket | None = None) -> None:
        current = self.active.get(client_id)
        if current is None:
            return
        if websocket is not None and current is not websocket:
            return
        self.active.pop(client_id, None)
        for query_id, session in list(self._queries.items()):
            if session.client_id == client_id and not session.done:
                session.done = True
                session.queue.put_nowait({"event": "error", "message": "Box disconnected"})
        for pending in list(self._asr.values()):
            if pending.client_id == client_id and not pending.future.done():
                pending.future.set_exception(ConnectionError("Box disconnected"))
        for pending in list(self._projects.values()):
            if pending.client_id == client_id and not pending.future.done():
                pending.future.set_exception(ConnectionError("Box disconnected"))

    def is_connected(self, client_id: str) -> bool:
        return client_id in self.active

    def connected_clients(self) -> list[str]:
        return list(self.active.keys())

    # ---- 发送 ----
    async def send(self, client_id: str, payload: dict[str, Any]) -> None:
        ws = self.active.get(client_id)
        if ws is None:
            raise ConnectionError(f"Box {client_id} not connected")
        await ws.send_json(payload)

    # ---- 查询（流式） ----
    async def stream_query(
        self, client_id: str, project_name: str, question: str, timeout: float = 90.0
    ) -> AsyncIterator[dict[str, Any]]:
        if not self.is_connected(client_id):
            yield {"event": "error", "message": "Box not connected"}
            return
        query_id = uuid4().hex
        session = _QuerySession(client_id=client_id)
        self._queries[query_id] = session
        try:
            try:
                await self.send(client_id, {
                    "type": "query", "id": query_id,
                    "project_name": project_name, "question": question,
                })
            except Exception as exc:  # noqa: BLE001
                yield {"event": "error", "message": f"Send failed: {exc}"}
                return
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    yield {"event": "error", "message": "Query timeout"}
                    return
                try:
                    item = await asyncio.wait_for(session.queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    yield {"event": "error", "message": "Query timeout"}
                    return
                event = item.get("event")
                if event == "chunk":
                    yield item
                elif event == "done":
                    yield item
                    return
                elif event == "error":
                    yield item
                    return
        finally:
            self._queries.pop(query_id, None)

    def close_query(self, query_id: str) -> None:
        self._queries.pop(query_id, None)

    # ---- 语音转写 ----
    async def transcribe_audio(
        self, client_id: str, audio: str, audio_format: str = "wav", timeout: float = 40.0
    ) -> dict[str, Any]:
        request_id = uuid4().hex
        loop = asyncio.get_running_loop()
        pending = _Pending(client_id=client_id, future=loop.create_future())
        self._asr[request_id] = pending
        try:
            await self.send(client_id, {
                "type": "asr_request", "id": request_id,
                "audio": audio, "format": audio_format,
            })
            return await asyncio.wait_for(pending.future, timeout=timeout)
        finally:
            self._asr.pop(request_id, None)

    # ---- 盒子项目列表 ----
    async def get_projects(self, client_id: str, timeout: float = 5.0) -> list[dict[str, Any]]:
        request_id = uuid4().hex
        loop = asyncio.get_running_loop()
        pending = _Pending(client_id=client_id, future=loop.create_future())
        self._projects[request_id] = pending
        try:
            await self.send(client_id, {"type": "get_projects", "id": request_id})
            result = await asyncio.wait_for(pending.future, timeout=timeout)
            return result if isinstance(result, list) else []
        finally:
            self._projects.pop(request_id, None)

    # ---- 上行消息分发 ----
    async def handle_incoming(self, client_id: str, message: dict[str, Any]) -> None:
        msg_type = message.get("type")
        request_id = message.get("id")
        if msg_type == "query_chunk":
            session = self._queries.get(request_id)
            if session is None or session.client_id != client_id or session.done:
                return
            content = message.get("content", "") or ""
            session.chunks.append(content)
            session.queue.put_nowait({"event": "chunk", "content": content})
        elif msg_type in ("query_done", "query_response"):
            session = self._queries.get(request_id)
            if session is None or session.client_id != client_id or session.done:
                return
            error = message.get("error")
            if error:
                session.done = True
                session.queue.put_nowait({"event": "error", "message": str(error)})
                return
            answer = message.get("answer") or message.get("full_answer")
            if not answer:
                answer = "".join(session.chunks)
            session.done = True
            session.queue.put_nowait({"event": "done", "full_answer": answer})
        elif msg_type == "asr_response":
            pending = self._asr.get(request_id)
            if pending is not None and pending.client_id == client_id and not pending.future.done():
                pending.future.set_result(message)
        elif msg_type == "projects_response":
            pending = self._projects.get(request_id)
            if pending is not None and pending.client_id == client_id and not pending.future.done():
                projects = message.get("projects")
                pending.future.set_result(projects if isinstance(projects, list) else [])
        elif msg_type == "ping":
            try:
                await self.send(client_id, {"type": "pong", "timestamp": int(time.time())})
            except Exception:  # noqa: BLE001
                pass
        else:
            log.debug("忽略未知消息类型：%s", msg_type)


manager = ConnectionManager()
