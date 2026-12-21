"""数据模型。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


class Client(Base):
    """一个接入的企业微信应用（corp）对应一个盒子客户端。"""

    __tablename__ = "clients"

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    corp_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    secret: Mapped[str] = mapped_column(String(128), nullable=False)
    auth_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ClientProject(Base):
    """盒子与项目的绑定关系（一个盒子可绑定多个项目）。"""

    __tablename__ = "client_projects"
    __table_args__ = (UniqueConstraint("client_id", "project_id", name="uq_client_project"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_name: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class GroupProjectMap(Base):
    """企业微信群聊（chat_id）到项目的归属映射，按 client 隔离。"""

    __tablename__ = "group_project_map"
    __table_args__ = (UniqueConstraint("client_id", "chat_id", name="uq_client_chat"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    chat_id: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RawMessage(Base):
    """会话存档原始消息（加密体 + 解密后的明文）。"""

    __tablename__ = "raw_messages"
    __table_args__ = (
        UniqueConstraint("client_id", "msg_id", name="uq_client_msg"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    corp_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    msg_id: Mapped[str] = mapped_column(String(128), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    chat_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    sender: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    create_time: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    msgtype: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    encrypt_random_key: Mapped[str] = mapped_column(Text, nullable=False, default="")
    encrypt_chat_msg: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 解密后的明文 JSON（可能为空：解密失败时仍保留密文）
    plain_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SeqControl(Base):
    """每个 corp 的会话存档拉取游标。"""

    __tablename__ = "seq_control"

    corp_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MediaFile(Base):
    """从企业微信下载并缓存的媒体文件（图片 / 语音 / 视频 / 文件）。"""

    __tablename__ = "media_files"
    __table_args__ = (UniqueConstraint("client_id", "msg_id", name="uq_media_client_msg"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    msg_id: Mapped[str] = mapped_column(String(128), nullable=False)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False, default="file")
    filename: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    relative_path: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AdminAudit(Base):
    """运维操作审计日志（配置变更等）。"""

    __tablename__ = "admin_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


__all__ = [
    "Client",
    "ClientProject",
    "GroupProjectMap",
    "RawMessage",
    "SeqControl",
    "MediaFile",
    "AdminAudit",
]
