"""WebSocket 长连接与查询/转写/项目列表协议测试。"""

from __future__ import annotations

import time
import threading


def _register(client):
    resp = client.post(
        "/register",
        json={"corp_id": "corp-ws", "secret": "sec-ws", "client_id": "box-ws"},
        headers={"X-Register-Token": "test-register-token"},
    )
    assert resp.status_code == 200
    return resp.json()


def _auth_ws(ws, client_id, auth_key):
    from app.security import hmac_sha256_hex

    ts = int(time.time())
    ws.send_json({
        "type": "auth", "client_id": client_id, "timestamp": ts,
        "signature": hmac_sha256_hex(auth_key, f"{client_id}{ts}"),
    })
    return ws.receive_json()


def test_ws_auth_ok_and_ping(cloud_client):
    data = _register(cloud_client)
    with cloud_client.websocket_connect("/ws/box-ws") as ws:
        assert _auth_ws(ws, "box-ws", data["auth_key"]) == {"type": "auth_ok"}

        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong" and "timestamp" in pong

        # 未知类型被安全忽略，连接不断
        ws.send_json({"type": "unknown", "id": "u1"})
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


def test_ws_auth_failure(cloud_client):
    _register(cloud_client)
    with cloud_client.websocket_connect("/ws/box-ws") as ws:
        ws.send_json({"type": "auth", "client_id": "box-ws", "timestamp": int(time.time()), "signature": "bad"})
        try:
            ws.receive_json()
            raise AssertionError("应当被关闭")
        except AssertionError:
            raise
        except Exception:
            pass


def test_projects_and_query_stream_through_ws(cloud_client):
    """端到端：客户端通过 WS 扮演盒子，调用 public 接口触发 get_projects 与流式问答。"""
    data = _register(cloud_client)

    def box_side():
        with cloud_client.websocket_connect("/ws/box-ws") as ws:
            assert _auth_ws(ws, "box-ws", data["auth_key"]) == {"type": "auth_ok"}
            # 1) 项目列表请求
            req = ws.receive_json()
            assert req["type"] == "get_projects"
            ws.send_json({"type": "projects_response", "id": req["id"],
                          "projects": [{"id": "p1", "name": "项目一"}]})
            # 2) 流式问答
            req = ws.receive_json()
            assert req["type"] == "query"
            assert req["question"] == "什么是 RAG"
            ws.send_json({"type": "query_chunk", "id": req["id"], "content": "检索"})
            ws.send_json({"type": "query_chunk", "id": req["id"], "content": "增强"})
            ws.send_json({"type": "query_done", "id": req["id"], "answer": ""})
            # 3) 语音转写
            req = ws.receive_json()
            assert req["type"] == "asr_request"
            ws.send_json({"type": "asr_response", "id": req["id"], "success": True, "text": "转写结果"})
            time.sleep(0.3)

    t = threading.Thread(target=box_side, daemon=True)
    t.start()
    time.sleep(0.4)

    resp = cloud_client.get("/api/public/projects?client_id=box-ws", headers={"X-Api-Key": "test-public-key"})
    assert resp.status_code == 200
    assert resp.json() == {"connected": True, "projects": [{"id": "p1", "name": "项目一"}]}

    resp = cloud_client.post(
        "/api/public/query_stream",
        json={"client_id": "box-ws", "project_name": "proj", "question": "什么是 RAG"},
        headers={"X-Api-Key": "test-public-key"},
    )
    assert resp.status_code == 200, resp.text
    text = resp.text
    assert "检索" in text and "增强" in text and "检索增强" in text and "done" in text

    resp = cloud_client.post(
        "/api/public/transcribe",
        json={"client_id": "box-ws", "audio": "UklGRg==", "format": "wav"},
        headers={"X-Api-Key": "test-public-key"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True and body["text"] == "转写结果"
    t.join(timeout=5)


def test_public_query_offline(cloud_client):
    _register(cloud_client)
    resp = cloud_client.post(
        "/api/public/query",
        json={"client_id": "box-ws", "project_name": "proj", "question": "q"},
        headers={"X-Api-Key": "test-public-key"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["answer"] == "" and "not connected" in body["error"]
