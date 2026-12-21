"""企业微信会话存档 SDK 封装（盒子侧，与云端使用同一份 ctypes 定义）。"""

from __future__ import annotations

import base64
import ctypes
import json
import os
from typing import Any

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA


class Slice(ctypes.Structure):
    _fields_ = [("buf", ctypes.c_char_p), ("len", ctypes.c_uint32)]


class MediaData(ctypes.Structure):
    _fields_ = [
        ("outindexbuf", ctypes.c_char_p),
        ("out_len", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("data_len", ctypes.c_int),
        ("is_finish", ctypes.c_int),
    ]


class WeComSdkError(RuntimeError):
    pass


def decrypt_random_key(encrypted_b64: str, private_key_path: str) -> bytes:
    """RSA PKCS#1 v1.5 解密 encrypt_random_key。"""
    with open(private_key_path, "rb") as f:
        private_key = RSA.import_key(f.read())
    cipher = PKCS1_v1_5.new(private_key)
    encrypted = base64.b64decode(encrypted_b64)
    try:
        key = cipher.decrypt(encrypted, None)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        key = None
    if not key:
        raise ValueError("decrypt encrypt_random_key failed")
    return key


class WeComSDK:
    def __init__(self, sdk_path: str | None = None):
        path = sdk_path or os.environ.get("SDK_PATH", "/opt/WeWorkFinanceSdk/libWeWorkFinanceSdk_C.so")
        if not os.path.exists(path):
            raise WeComSdkError(
                f"未找到企业微信会话存档 SDK 动态库：{path}（请从企业微信后台下载并配置 SDK_PATH）"
            )
        self.sdk = ctypes.cdll.LoadLibrary(path)
        self._setup_functions()

    def _setup_functions(self) -> None:
        self.sdk.NewSdk.restype = ctypes.c_void_p
        self.sdk.DestroySdk.argtypes = [ctypes.c_void_p]
        self.sdk.Init.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        self.sdk.Init.restype = ctypes.c_int
        self.sdk.NewSlice.restype = ctypes.POINTER(Slice)
        self.sdk.FreeSlice.argtypes = [ctypes.POINTER(Slice)]
        self.sdk.GetChatData.argtypes = [
            ctypes.c_void_p, ctypes.c_uint64, ctypes.c_uint32,
            ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int,
            ctypes.POINTER(Slice),
        ]
        self.sdk.GetChatData.restype = ctypes.c_int
        self.sdk.DecryptData.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(Slice)]
        self.sdk.DecryptData.restype = ctypes.c_int
        self.sdk.GetContentFromSlice.restype = ctypes.c_char_p
        self.sdk.NewMediaData.restype = ctypes.POINTER(MediaData)
        self.sdk.FreeMediaData.argtypes = [ctypes.POINTER(MediaData)]
        self.sdk.GetMediaData.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p,
            ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int,
            ctypes.POINTER(MediaData),
        ]
        self.sdk.GetMediaData.restype = ctypes.c_int

    def new_sdk(self) -> int:
        return self.sdk.NewSdk()

    def destroy_sdk(self, handle: int) -> None:
        self.sdk.DestroySdk(handle)

    def init(self, handle: int, corp_id: str, secret: str) -> int:
        return self.sdk.Init(handle, corp_id.encode(), secret.encode())

    def get_chat_data(self, handle: int, seq: int, limit: int = 100) -> tuple[list[dict[str, Any]], int]:
        slice_ptr = self.sdk.NewSlice()
        try:
            ret = self.sdk.GetChatData(handle, int(seq), int(limit), b"", b"", 30, slice_ptr)
            if ret != 0:
                raise WeComSdkError(f"GetChatData failed: {ret}")
            content = self.sdk.GetContentFromSlice(slice_ptr).decode("utf-8")
            data = json.loads(content) if content else {}
            return data.get("chatdata", []), int(data.get("next_seq", seq) or seq)
        finally:
            self.sdk.FreeSlice(slice_ptr)

    def decrypt_data(self, random_key: bytes, encrypt_chat_msg: str) -> dict[str, Any]:
        msg_slice = self.sdk.NewSlice()
        try:
            ret = self.sdk.DecryptData(random_key, encrypt_chat_msg.encode("utf-8"), msg_slice)
            if ret != 0:
                raise WeComSdkError(f"DecryptData failed: {ret}")
            plain = self.sdk.GetContentFromSlice(msg_slice).decode("utf-8")
            return json.loads(plain) if plain else {}
        finally:
            self.sdk.FreeSlice(msg_slice)

    def get_media_data(self, handle: int, sdkfileid: str, save_path: str) -> bool:
        os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
        index_buf = b""
        sdkfileid_bytes = sdkfileid.encode("utf-8")
        with open(save_path, "wb") as f:
            while True:
                media_data = self.sdk.NewMediaData()
                try:
                    ret = self.sdk.GetMediaData(
                        handle, index_buf, sdkfileid_bytes, b"", b"", 30, media_data
                    )
                    if ret != 0:
                        return False
                    d_len = media_data.contents.data_len
                    is_fin = media_data.contents.is_finish
                    if d_len > 0 and media_data.contents.data:
                        f.write(ctypes.string_at(media_data.contents.data, d_len))
                    if is_fin == 1:
                        break
                    index_buf = media_data.contents.outindexbuf or b""
                finally:
                    self.sdk.FreeMediaData(media_data)
        return True
