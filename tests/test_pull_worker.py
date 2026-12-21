"""拉取 worker 测试：用假的 SDK 模拟企业微信会话存档接口。"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA


class FakeSDK:
    """模拟 WeComSDK：返回预设消息、解密结果和媒体内容。"""

    def __init__(self, messages, plains, media_bytes=b"MEDIA"):
        self.messages = messages
        self.plains = plains
        self.media_bytes = media_bytes
        self.next_seq = max([m["seq"] for m in messages], default=0)
        self.init_ret = 0

    def new_sdk(self):
        return 1

    def destroy_sdk(self, handle):
        pass

    def init(self, handle, corp_id, secret):
        return self.init_ret

    def get_chat_data(self, handle, seq, limit=100):
        pending = [m for m in self.messages if m["seq"] > seq]
        return pending[:limit], self.next_seq

    def decrypt_data(self, random_key, encrypt_chat_msg):
        return self.plains[encrypt_chat_msg]

    def get_media_data(self, handle, sdkfileid, save_path):
        with open(save_path, "wb") as f:
            f.write(self.media_bytes)
        return True


def _prepare(cloud_env, monkeypatch):
    from app import pull_worker
    from app.config import get_settings
    from app.models import Client, GroupProjectMap
    from app import database as dbmod

    key = RSA.generate(2048)
    pem = cloud_env["media_dir"] / "private.pem"
    pem.write_bytes(key.export_key())
    monkeypatch.setenv("PRIVATE_KEY_PATH", str(pem))
    from app import config as cloud_config
    cloud_config.reset_settings_cache()

    enc_key = base64.b64encode(PKCS1_v1_5.new(key.publickey()).encrypt(b"k" * 16)).decode()

    session = dbmod.SessionLocal()
    session.add(Client(client_id="box-1", corp_id="corp-1", secret="s", auth_key="auth"))
    session.add(GroupProjectMap(client_id="box-1", chat_id="room-1", project_id="proj-a"))
    session.commit()
    session.close()

    messages = [
        {"msgid": "m1", "seq": 10, "encrypt_random_key": enc_key, "encrypt_chat_msg": "c1", "createtime": 100},
        {"msgid": "m2", "seq": 11, "encrypt_random_key": enc_key, "encrypt_chat_msg": "c2", "createtime": 101},
        {"msgid": "m3", "seq": 12, "encrypt_random_key": enc_key, "encrypt_chat_msg": "c3", "createtime": 102},
    ]
    plains = {
        "c1": {"msgtype": "text", "text": {"content": "你好"}, "roomid": "room-1", "from": "u1", "msgtime": 100},
        "c2": {"msgtype": "image", "image": {"sdkfileid": "sdk-img-1"}, "roomid": "room-1", "from": "u2", "msgtime": 101},
        "c3": {"msgtype": "file", "file": {"sdkfileid": "sdk-file-1", "filename": "a.pdf"}, "chatid": "single-1", "from": "u3", "msgtime": 102},
    }
    return pull_worker, FakeSDK(messages, plains), get_settings()


def test_pull_messages_and_media(cloud_env, monkeypatch):
    pull_worker, sdk, settings = _prepare(cloud_env, monkeypatch)
    from app import database as dbmod
    from app.models import MediaFile, RawMessage, SeqControl

    result = pull_worker.pull_messages_for_client(
        sdk, "box-1", "corp-1", "s", settings.private_key_path, settings.media_dir, dbmod.SessionLocal,
    )
    assert result["pulled"] == 3
    assert result["stored"] == 3
    assert result["seq"] == 12

    session = dbmod.SessionLocal()
    rows = {r.msg_id: r for r in session.query(RawMessage).all()}
    assert rows["m1"].plain_text and rows["m1"].project_id == "proj-a"
    assert rows["m1"].msgtype == "text"
    assert rows["m2"].msgtype == "image"
    assert rows["m2"].project_id == "proj-a"
    media = {m.msg_id: m for m in session.query(MediaFile).all()}
    assert set(media) == {"m2", "m3"}
    assert media["m2"].relative_path == "box-1/proj-a/m2.jpg"
    assert media["m3"].relative_path == "box-1/_unassigned/m3.bin"
    assert (cloud_env["media_dir"] / media["m2"].relative_path).read_bytes() == b"MEDIA"
    assert session.get(SeqControl, "corp-1").seq == 12
    session.close()

    # 第二次拉取：没有新消息，游标不变，不重复入库
    again = pull_worker.pull_messages_for_client(
        sdk, "box-1", "corp-1", "s", settings.private_key_path, settings.media_dir, dbmod.SessionLocal,
    )
    assert again["pulled"] == 0
    assert again["stored"] == 0
    assert again["seq"] == 12


def test_pull_failure_does_not_advance_seq(cloud_env, monkeypatch):
    pull_worker, sdk, settings = _prepare(cloud_env, monkeypatch)
    sdk.init_ret = -1
    from app import database as dbmod
    from app.models import SeqControl

    try:
        pull_worker.pull_messages_for_client(
            sdk, "box-1", "corp-1", "s", settings.private_key_path, settings.media_dir, dbmod.SessionLocal,
        )
        raise AssertionError("应当抛错")
    except RuntimeError:
        pass
    session = dbmod.SessionLocal()
    row = session.get(SeqControl, "corp-1")
    assert row is None or row.seq == 0
    session.close()


def test_decrypt_failure_keeps_message(cloud_env, monkeypatch):
    pull_worker, sdk, settings = _prepare(cloud_env, monkeypatch)
    sdk.plains["c1"] = sdk.plains["c1"]
    bad = {"msgid": "bad1", "seq": 20, "encrypt_random_key": "!!!not-base64!!!", "encrypt_chat_msg": "x", "createtime": 200}
    sdk.messages.append(bad)
    sdk.next_seq = 20
    from app import database as dbmod
    from app.models import RawMessage

    result = pull_worker.pull_messages_for_client(
        sdk, "box-1", "corp-1", "s", settings.private_key_path, settings.media_dir, dbmod.SessionLocal,
    )
    assert result["stored"] == 4
    session = dbmod.SessionLocal()
    row = session.query(RawMessage).filter_by(msg_id="bad1").first()
    assert row is not None and row.plain_text == ""
    session.close()
