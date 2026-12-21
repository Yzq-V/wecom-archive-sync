"""盒子侧测试：设备 ID、处理器、运行时消息落库与轮询。"""

from __future__ import annotations

import base64
import json

import pytest


def test_device_id_is_stable_base64url():
    import re

    from agent.device_id import collect_fingerprint, generate_device_id

    # 本机总能拿到 platform.node / machine / uuid.getnode
    assert collect_fingerprint()
    first = generate_device_id()
    assert first is not None and len(first) == 32
    assert generate_device_id() == first
    assert re.fullmatch(r"[A-Za-z0-9_-]{32}", first)


def test_echo_query_handler():
    from agent.handlers import EchoQueryHandler

    chunks = list(EchoQueryHandler().stream("项目A", "问题"))
    assert any("问题" in c for c in chunks)
    assert "项目A" in chunks[0]


def test_http_query_handler_parses_sse_and_json(monkeypatch):
    from agent import handlers

    class FakeResp:
        def __init__(self, ctype, lines=None, data=None):
            self.headers = {"Content-Type": ctype}
            self._lines = lines or []
            self._data = data

        def raise_for_status(self):
            pass

        def iter_lines(self, decode_unicode=True):
            yield from self._lines

        def json(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sse_lines = [
        'data: {"content": "你"}', "", 'data: {"delta": "好"}',
        "data: [DONE]", 'data: {"content": "不该出现"}',
    ]
    monkeypatch.setattr(handlers.requests, "post",
                        lambda *a, **k: FakeResp("text/event-stream", lines=sse_lines))
    h = handlers.HttpQueryHandler("http://x/q")
    assert list(h.stream("p", "q")) == ["你", "好"]

    monkeypatch.setattr(handlers.requests, "post",
                        lambda *a, **k: FakeResp("application/json", data={"answer": "完整答案"}))
    assert list(h.stream("p", "q")) == ["完整答案"]


def test_build_handlers_validation():
    from agent.config import Settings
    from agent.handlers import (
        EchoQueryHandler,
        HttpAsrHandler,
        HttpQueryHandler,
        NoneAsrHandler,
        OpenAIQueryHandler,
        build_asr_handler,
        build_query_handler,
    )

    s = Settings(box_query_handler="echo", box_asr_handler="none")
    assert isinstance(build_query_handler(s), EchoQueryHandler)
    assert isinstance(build_asr_handler(s), NoneAsrHandler)
    assert isinstance(build_query_handler(Settings(box_query_handler="http", box_query_http_url="http://x")), HttpQueryHandler)
    assert isinstance(build_query_handler(Settings(
        box_query_handler="openai", box_query_openai_base_url="http://x", box_query_openai_model="m")), OpenAIQueryHandler)
    assert isinstance(build_asr_handler(Settings(box_asr_handler="http", box_asr_http_url="http://x")), HttpAsrHandler)
    with pytest.raises(ValueError):
        build_query_handler(Settings(box_query_handler="nope"))
    with pytest.raises(ValueError):
        build_query_handler(Settings(box_query_handler="http", box_query_http_url=""))


def test_auth_headers_match_cloud_signature():
    from agent.ws_client import auth_headers, ws_auth_payload
    from app.security import sign_request, verify_ws_auth

    headers = auth_headers("cid", "key", "GET", "/api/cid/messages", "limit=10", timestamp=123)
    assert headers["X-Client-Id"] == "cid"
    assert headers["X-Signature"] == sign_request("key", "GET", "/api/cid/messages", "limit=10", 123)

    payload = ws_auth_payload("cid", "key", timestamp=123)
    assert verify_ws_auth("key", "cid", payload["timestamp"], payload["signature"], now=123)


def test_box_runtime_handles_messages_and_query(box_env):
    from agent.config import Settings
    from agent.ws_client import BoxRuntime
    from agent import store

    runtime = BoxRuntime(Settings(box_query_handler="echo"), client_id="box-1", auth_key="k")

    sent = []
    runtime.send = lambda payload: sent.append(payload) or True

    assert runtime.handle_message({
        "msg_id": "m1", "chat_id": "room-1", "sender": "u1", "create_time": 10,
        "msgtype": "text", "project_id": "p1", "plain_text": json.dumps({"msgtype": "text", "text": {"content": "你好"}}),
    }) is True
    # 重复消息不重复入库
    assert runtime.handle_message({"msg_id": "m1", "chat_id": "room-1", "msgtype": "text", "plain_text": "{}"}) is False
    assert store.count_messages() == 1
    assert store.get_group_project("room-1") == "p1"
    projects = runtime.list_projects()
    assert projects == [{"id": "p1", "name": "p1"}]

    thread = runtime.handle_query({"id": "q1", "project_name": "p1", "question": "为什么"})
    thread.join(timeout=5)
    types = [p["type"] for p in sent]
    assert types[0] == "query_chunk" and types[-1] == "query_done"
    assert "为什么" in "".join(p.get("content", "") for p in sent if p["type"] == "query_chunk")


def test_box_runtime_query_error_and_asr(box_env):
    from agent.config import Settings
    from agent.ws_client import BoxRuntime

    class BoomQuery:
        def stream(self, project_name, question):
            raise RuntimeError("后端挂了")
            yield ""  # pragma: no cover

    class FakeAsr:
        def transcribe(self, audio, audio_format="wav"):
            assert audio == b"RIFF"
            return "转写文本"

    runtime = BoxRuntime(Settings(), query_handler=BoomQuery(), asr_handler=FakeAsr())
    sent = []
    runtime.send = lambda payload: sent.append(payload) or True

    runtime.handle_query({"id": "q2", "project_name": "", "question": "q"}).join(timeout=5)
    assert sent[-1] == {"type": "query_response", "id": "q2", "answer": "", "error": "后端挂了"}

    runtime.handle_asr({"id": "a1", "audio": base64.b64encode(b"RIFF").decode(), "format": "wav"}).join(timeout=5)
    assert sent[-1] == {"type": "asr_response", "id": "a1", "success": True, "text": "转写文本"}


def test_poll_once_updates_cursor(box_env):
    from agent.config import Settings
    from agent.ws_client import BoxRuntime, poll_once

    runtime = BoxRuntime(Settings(cloud_http_url="http://cloud.test"), client_id="box-1", auth_key="k")
    pages = [
        [{"id": 5, "msg_id": "m5", "chat_id": "c", "msgtype": "text", "plain_text": "{}"}],
        [{"id": 7, "msg_id": "m7", "chat_id": "c", "msgtype": "text", "plain_text": "{}"}],
    ]
    calls = []

    class FakeResp:
        def __init__(self, rows):
            self._rows = rows

        def raise_for_status(self):
            pass

        def json(self):
            return self._rows

    class FakeSession:
        def get(self, url, headers=None, timeout=None):
            calls.append((url, headers))
            return FakeResp(pages[len(calls) - 1])

    assert poll_once(runtime, http_session=FakeSession()) == 1
    assert runtime.last_polled_id == 5
    assert poll_once(runtime, http_session=FakeSession()) == 1
    assert runtime.last_polled_id == 7
    assert "after_id=5" in calls[1][0]
    assert calls[1][1]["X-Signature"]


def test_extract_content_variants():
    from agent.ws_client import extract_content, extract_media_info

    assert extract_content("text", {"text": {"content": "hi"}}) == "hi"
    assert extract_content("file", {"file": {"filename": "a.pdf"}}) == "a.pdf"
    assert extract_content("voice", {"voice": {"text": "转写"}}) == "转写"
    assert extract_content("mixed", {"mixed": {"item": [
        {"type": "text", "text": {"content": "A"}}, {"type": "image", "image": {}},
        {"type": "text", "text": {"content": "B"}},
    ]}}) == "A\nB"
    assert extract_media_info("image", {"image": {"sdkfileid": "s1"}}) == ("s1", "")
