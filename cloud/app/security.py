"""安全工具：HMAC 签名、常量时间比较、Token 校验。"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hmac_sha256_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def sign_request(secret: str, method: str, path: str, query: str, timestamp: int) -> str:
    """对 `METHOD|path|query|timestamp` 做 HMAC-SHA256。"""
    string_to_sign = f"{method.upper()}|{path}|{query or ''}|{timestamp}"
    return hmac_sha256_hex(secret, string_to_sign)


def verify_request(
    secret: str,
    method: str,
    path: str,
    query: str,
    timestamp: str | int | None,
    signature: str | None,
    ttl_seconds: int = 300,
    now: int | None = None,
) -> bool:
    if not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    now = int(time.time()) if now is None else now
    if abs(now - ts) > ttl_seconds:
        return False
    expected = sign_request(secret, method, path, query, ts)
    return hmac.compare_digest(expected, signature)


def verify_ws_auth(secret: str, client_id: str, timestamp: str | int | None, signature: str | None,
                   ttl_seconds: int = 300, now: int | None = None) -> bool:
    if not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    now = int(time.time()) if now is None else now
    if abs(now - ts) > ttl_seconds:
        return False
    expected = hmac_sha256_hex(secret, f"{client_id}{ts}")
    return hmac.compare_digest(expected, signature)


def safe_equal(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def check_static_token(provided: str | None, expected: str) -> bool:
    """静态令牌校验：expected 为空时视为未配置，一律拒绝。"""
    if not expected:
        return False
    return safe_equal(provided, expected)
