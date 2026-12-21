"""会话存档拉取 worker：从企业微信拉取新消息、解密、入库并下载媒体。

可由 APScheduler 定时调度（`python -m app.pull_worker`），也可手动执行。
每个 corp（client）独立游标（seq_control.seq），失败时回滚，不推进游标。
"""

from __future__ import annotations

import base64
import json
import logging
import re
from datetime import datetime
from pathlib import Path

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings
from .database import SessionLocal, init_db
from .models import Client, GroupProjectMap, MediaFile, RawMessage, SeqControl
from .wecom_sdk import WeComSDK

logger = logging.getLogger("wecom.pull_worker")

EXT_MAP = {"image": "jpg", "file": "bin", "video": "mp4", "voice": "amr"}


def sanitize_component(value: str, default: str = "_") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or ""))
    return cleaned[:80] or default


def decrypt_random_key(encrypted_b64: str, private_key_path: str) -> bytes:
    """用企业微信后台生成的 RSA 私钥解密 encrypt_random_key。"""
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


def download_media_file(sdk: WeComSDK, handle: int, sdkfileid: str, save_path: str) -> bool:
    """分片下载媒体；成功且非空返回 True。"""
    try:
        ok = sdk.get_media_data(handle, sdkfileid, save_path)
        if ok and Path(save_path).exists() and Path(save_path).stat().st_size > 0:
            return True
    except Exception:  # noqa: BLE001
        logger.exception("下载媒体失败 sdkfileid=%s...", (sdkfileid or "")[:24])
    try:
        Path(save_path).unlink(missing_ok=True)
    except OSError:
        pass
    return False


def pull_messages_for_client(
    sdk: WeComSDK,
    client_id: str,
    corp_id: str,
    secret: str,
    private_key_path: str,
    media_dir: str,
    session_factory: sessionmaker = SessionLocal,
    batch_size: int | None = None,
) -> dict:
    """拉取单个 client 的新消息并落库，返回统计信息。"""
    settings = get_settings()
    batch_size = batch_size or settings.pull_batch_size
    session: Session = session_factory()
    handle = None
    stored = 0
    pulled = 0
    new_seq = 0
    try:
        seq_row = session.get(SeqControl, corp_id, with_for_update=True)
        if seq_row is None:
            seq_row = SeqControl(corp_id=corp_id, seq=0)
            session.add(seq_row)
            session.flush()
        current_seq = int(seq_row.seq or 0)

        handle = sdk.new_sdk()
        ret = sdk.init(handle, corp_id, secret)
        if ret != 0:
            raise RuntimeError(f"SDK Init failed: {ret}")

        messages, next_seq = sdk.get_chat_data(handle, current_seq, batch_size)
        pulled = len(messages)
        media_root = Path(media_dir)

        for msg in messages:
            msg_id = str(msg.get("msgid") or msg.get("msg_id") or "").strip()
            if not msg_id:
                continue
            exists = (
                session.query(RawMessage.id)
                .filter(RawMessage.client_id == client_id, RawMessage.msg_id == msg_id)
                .first()
            )
            if exists:
                continue

            plain: dict = {}
            plain_text = ""
            msgtype = "unknown"
            chat_id = sender = ""
            create_time = int(msg.get("createtime") or msg.get("seq") or 0)
            project_id = ""
            sdkfileid = ""

            try:
                random_key = decrypt_random_key(str(msg.get("encrypt_random_key", "")), private_key_path)
                plain = sdk.decrypt_data(random_key, str(msg.get("encrypt_chat_msg", "")))
                plain_text = json.dumps(plain, ensure_ascii=False)
                msgtype = str(plain.get("msgtype") or "unknown")
                chat_id = str(plain.get("roomid") or plain.get("chatid") or "")
                sender = str(plain.get("from") or msg.get("sender") or "")
                create_time = int(plain.get("msgtime") or create_time)
                # 企业微信明文结构：text.content / file.sdkfileid / voice.sdkfileid / image.sdkfileid ...
                type_node = plain.get(msgtype)
                if isinstance(type_node, dict):
                    sdkfileid = str(type_node.get("sdkfileid") or "")
                if not sdkfileid:
                    sdkfileid = str(plain.get("sdkfileid") or plain.get("sdkfile_id") or "")
                if msgtype == "mixed":
                    # 图文混排：取第一个带 sdkfileid 的子项
                    for item in (plain.get("mixed") or {}).get("item") or []:
                        if not isinstance(item, dict):
                            continue
                        sub = item.get(item.get("type") or "")
                        if isinstance(sub, dict) and sub.get("sdkfileid"):
                            sdkfileid = str(sub.get("sdkfileid") or "")
                            break
            except Exception as exc:  # noqa: BLE001
                logger.warning("解密消息失败 msg_id=%s: %s", msg_id, exc)

            with session.begin_nested():
                if chat_id:
                    mapping = (
                        session.query(GroupProjectMap)
                        .filter(GroupProjectMap.client_id == client_id, GroupProjectMap.chat_id == chat_id)
                        .first()
                    )
                    project_id = mapping.project_id if mapping else ""

                raw = RawMessage(
                    client_id=client_id,
                    corp_id=corp_id,
                    project_id=project_id,
                    msg_id=msg_id,
                    seq=int(msg.get("seq") or 0),
                    chat_id=chat_id,
                    sender=sender,
                    create_time=create_time,
                    msgtype=msgtype,
                    encrypt_random_key=str(msg.get("encrypt_random_key", "")),
                    encrypt_chat_msg=str(msg.get("encrypt_chat_msg", "")),
                    plain_text=plain_text,
                )
                session.add(raw)
                session.flush()
                stored += 1

                if sdkfileid and handle:
                    ext = EXT_MAP.get(msgtype, "bin")
                    filename = f"{sanitize_component(msg_id)}.{ext}"
                    folder = sanitize_component(project_id or "_unassigned")
                    rel_path = f"{sanitize_component(client_id)}/{folder}/{filename}"
                    save_path = media_root / rel_path
                    save_path.parent.mkdir(parents=True, exist_ok=True)
                    if download_media_file(sdk, handle, sdkfileid, str(save_path)):
                        session.add(MediaFile(
                            client_id=client_id,
                            msg_id=msg_id,
                            media_type=msgtype,
                            filename=filename,
                            relative_path=rel_path,
                            size=save_path.stat().st_size,
                        ))

        seqs = [int(m.get("seq") or 0) for m in messages]
        new_seq = max([current_seq, int(next_seq or 0)] + seqs)
        if messages and new_seq <= current_seq:
            new_seq = current_seq + len(messages)
        if new_seq != current_seq:
            seq_row.seq = new_seq
            seq_row.updated_at = datetime.utcnow()
        session.commit()
        return {"client_id": client_id, "corp_id": corp_id, "pulled": pulled, "stored": stored, "seq": new_seq}
    except Exception:
        session.rollback()
        raise
    finally:
        if handle:
            try:
                sdk.destroy_sdk(handle)
            except Exception:  # noqa: BLE001
                pass
        session.close()


def run_once(sdk: WeComSDK | None = None, session_factory: sessionmaker | None = None) -> list[dict]:
    """对所有已注册 client 执行一次拉取。单个 client 失败不影响其它 client。"""
    settings = get_settings()
    if sdk is None:
        sdk = WeComSDK(settings.sdk_path)
    session_factory = session_factory or SessionLocal
    session = session_factory()
    try:
        clients = session.query(Client).all()
    finally:
        session.close()

    results: list[dict] = []
    for client in clients:
        try:
            results.append(pull_messages_for_client(
                sdk, client.client_id, client.corp_id, client.secret,
                settings.private_key_path, settings.media_dir, session_factory,
            ))
        except Exception as exc:  # noqa: BLE001
            logger.exception("拉取 client=%s 失败", client.client_id)
            results.append({"client_id": client.client_id, "error": str(exc)})
    return results


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    results = run_once()
    for item in results:
        if "error" in item:
            logger.error("拉取失败 %s: %s", item["client_id"], item["error"])
        else:
            logger.info("拉取完成 client=%s pulled=%s stored=%s seq=%s",
                        item["client_id"], item["pulled"], item["stored"], item["seq"])
    return 0 if not any("error" in item for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
