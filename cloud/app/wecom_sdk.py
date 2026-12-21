"""企业微信会话存档 SDK 的 ctypes 封装。

依赖 Linux 动态库 libWeWorkFinanceSdk_C.so（企业微信官方提供，需自行下载并放到 SDK_PATH）。
接口与官方 C 头文件 `WeWorkFinanceSdk_C.h` 保持一致：

    WeWorkFinanceSdk_t* NewSdk();
    void DestroySdk(WeWorkFinanceSdk_t* sdk);
    int Init(WeWorkFinanceSdk_t* sdk, const char* corpid, const char* secret);
    int GetChatData(WeWorkFinanceSdk_t* sdk, unsigned long long seq, unsigned int limit,
                    const char* proxy, const char* passwd, int timeout, Slice_t* chatData);
    int DecryptData(const char* random_key, const char* encrypt_chat_msg, Slice_t* out);
    int GetMediaData(WeWorkFinanceSdk_t* sdk, const char* indexbuf, const char* sdkField,
                     const char* proxy, const char* passwd, int timeout, MediaData_t* mediaData);
    Slice_t* NewSlice();
    void FreeSlice(Slice_t* slice);
    char* GetContentFromSlice(Slice_t* slice);
    MediaData_t* NewMediaData();
    void FreeMediaData(MediaData_t* mediaData);
"""

from __future__ import annotations

import ctypes
import json
import os
from typing import Any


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


class WeComSDK:
    """会话存档 SDK 的薄封装。"""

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

    # ---- 生命周期 ----
    def new_sdk(self) -> int:
        return self.sdk.NewSdk()

    def destroy_sdk(self, handle: int) -> None:
        self.sdk.DestroySdk(handle)

    def init(self, handle: int, corp_id: str, secret: str) -> int:
        return self.sdk.Init(handle, corp_id.encode(), secret.encode())

    # ---- 拉取与解密 ----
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

    # ---- 媒体下载 ----
    def get_media_data(self, handle: int, sdkfileid: str, save_path: str) -> bool:
        """分片拉取媒体并写入 save_path；成功返回 True。"""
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


# 向后兼容别名
FinanceSdk = WeComSDK
