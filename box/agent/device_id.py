"""稳定的盒子设备 ID：基于硬件指纹生成，不依赖 sudo 或 shell 命令。"""

from __future__ import annotations

import base64
import hashlib
import platform
import uuid
from pathlib import Path


def _read_first(paths: list[str]) -> str:
    for p in paths:
        try:
            text = Path(p).read_text(encoding="utf-8", errors="ignore").strip()
            if text:
                return text
        except OSError:
            continue
    return ""


def collect_fingerprint() -> list[str]:
    parts = [
        _read_first(["/etc/machine-id", "/var/lib/dbus/machine-id"]),
        _read_first(["/sys/class/dmi/id/product_uuid", "/sys/devices/virtual/dmi/id/product_uuid"]),
        _read_first(["/sys/class/dmi/id/board_serial"]),
        platform.node(),
        platform.machine(),
        str(uuid.getnode()),
    ]
    return [p for p in parts if p]


def generate_device_id() -> str | None:
    """生成 32 位十六进制设备 ID；拿不到任何硬件信息时返回 None（由调用方回退随机 ID）。"""
    parts = collect_fingerprint()
    if not parts:
        return None
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:32]


def fallback_random_id() -> str:
    return uuid.uuid4().hex
