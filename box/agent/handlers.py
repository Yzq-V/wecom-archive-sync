"""可插拔的查询处理器（QueryHandler）与语音转写处理器（AsrHandler）。

盒子只负责“把项目名 + 问题交给处理器，并把流式结果发回云端”，
至于后面接的是 RAGFlow、Dify、自研 RAG、OpenAI 兼容大模型还是本地 Ollama，
都由这里的处理器决定 —— 这就是“即插即用”的扩展点。
"""

from __future__ import annotations

import json
import logging
from typing import Iterator, Protocol, runtime_checkable

import requests

from .config import Settings

log = logging.getLogger("wecom.box.handlers")


# ============================================================
# 查询处理器
# ============================================================
@runtime_checkable
class QueryHandler(Protocol):
    def stream(self, project_name: str, question: str) -> Iterator[str]: ...


class EchoQueryHandler:
    """演示用：把问题回显成几段流式文本，便于联调协议。"""

    def stream(self, project_name: str, question: str) -> Iterator[str]:
        prefix = f"[{project_name}] " if project_name else ""
        yield f"{prefix}收到问题："
        yield question
        yield "（当前为 echo 处理器，请在 box/.env 中配置 BOX_QUERY_HANDLER=http 或 openai 接入真实问答后端）"


class HttpQueryHandler:
    """把问题 POST 到外部 HTTP 接口。

    请求体：{"project_name": ..., "question": ...}
    响应支持两种：
      1) 普通 JSON：{"answer": "..."}（也兼容 content / text 字段）
      2) SSE（Content-Type: text/event-stream）：每行 `data: {...}`，
         取 content / delta / answer / text 字段；`data: [DONE]` 结束。
    """

    def __init__(self, url: str, token: str = "", timeout: float = 60.0):
        if not url:
            raise ValueError("BOX_QUERY_HTTP_URL 未配置")
        self.url = url
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def stream(self, project_name: str, question: str) -> Iterator[str]:
        payload = {"project_name": project_name, "question": question}
        with requests.post(self.url, json=payload, headers=self._headers(),
                           stream=True, timeout=self.timeout) as resp:
            resp.raise_for_status()
            ctype = resp.headers.get("Content-Type", "") or ""
            if "text/event-stream" in ctype:
                for raw_line in resp.iter_lines(decode_unicode=True):
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        if data_str:
                            yield data_str
                        continue
                    if isinstance(data, dict):
                        if data.get("error"):
                            raise RuntimeError(str(data["error"]))
                        if data.get("event") in ("done", "finished"):
                            break
                        text = data.get("content") or data.get("delta") or data.get("answer") or data.get("text") or ""
                    else:
                        text = data if isinstance(data, str) else ""
                    if text:
                        yield text
            else:
                data = resp.json()
                if isinstance(data, dict):
                    if data.get("error"):
                        raise RuntimeError(str(data["error"]))
                    text = data.get("answer") or data.get("content") or data.get("text") or ""
                else:
                    text = str(data)
                if text:
                    yield text


class OpenAIQueryHandler:
    """OpenAI 兼容的 /chat/completions 流式接口（DeepSeek、通义、Ollama 等均可）。"""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120.0):
        if not base_url or not model:
            raise ValueError("BOX_QUERY_OPENAI_BASE_URL / BOX_QUERY_OPENAI_MODEL 未配置")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def stream(self, project_name: str, question: str) -> Iterator[str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        system = (
            "你是项目知识助手。请只依据项目知识库中的信息回答用户问题，"
            "不要编造。如信息不足，请明确说明。"
        )
        if project_name:
            system += f" 当前项目：{project_name}。"
        payload = {
            "model": self.model,
            "stream": True,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": question},
            ],
        }
        with requests.post(self.url, json=payload, headers=headers,
                           stream=True, timeout=self.timeout) as resp:
            resp.raise_for_status()
            for raw_line in resp.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if data.get("error"):
                    raise RuntimeError(str(data["error"]))
                choices = data.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content")
                if content:
                    yield content


# ============================================================
# 语音转写处理器
# ============================================================
@runtime_checkable
class AsrHandler(Protocol):
    def transcribe(self, audio_bytes: bytes, audio_format: str = "wav") -> str: ...


class NoneAsrHandler:
    """未配置 ASR 时的默认处理器：明确返回不可用。"""

    def transcribe(self, audio_bytes: bytes, audio_format: str = "wav") -> str:
        raise RuntimeError("ASR 未配置（BOX_ASR_HANDLER=none）")


class HttpAsrHandler:
    """把音频 POST 到外部 ASR 服务：JSON {"audio": base64, "format": ...} → {"text": ...}。"""

    def __init__(self, url: str, token: str = "", timeout: float = 40.0):
        if not url:
            raise ValueError("BOX_ASR_HTTP_URL 未配置")
        self.url = url
        self.token = token
        self.timeout = timeout

    def transcribe(self, audio_bytes: bytes, audio_format: str = "wav") -> str:
        import base64

        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        payload = {"audio": base64.b64encode(audio_bytes).decode("ascii"), "format": audio_format}
        resp = requests.post(self.url, json=payload, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            if data.get("error"):
                raise RuntimeError(str(data["error"]))
            return str(data.get("text") or "")
        return str(data)


# ============================================================
# 工厂
# ============================================================
def build_query_handler(settings: Settings) -> QueryHandler:
    kind = (settings.box_query_handler or "echo").strip().lower()
    if kind == "echo":
        return EchoQueryHandler()
    if kind == "http":
        return HttpQueryHandler(settings.box_query_http_url, settings.box_query_http_token)
    if kind == "openai":
        return OpenAIQueryHandler(
            settings.box_query_openai_base_url, settings.box_query_openai_api_key,
            settings.box_query_openai_model,
        )
    raise ValueError(f"未知的 BOX_QUERY_HANDLER：{kind}（可选 echo / http / openai）")


def build_asr_handler(settings: Settings) -> AsrHandler:
    kind = (settings.box_asr_handler or "none").strip().lower()
    if kind == "none":
        return NoneAsrHandler()
    if kind == "http":
        return HttpAsrHandler(settings.box_asr_http_url, settings.box_asr_http_token)
    raise ValueError(f"未知的 BOX_ASR_HANDLER：{kind}（可选 none / http）")
