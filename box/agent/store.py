"""盒子本地存储操作。"""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import WecomGroup, WecomMessage


def get_group_project(chat_id: str, session: Session | None = None) -> str:
    own = session is None
    db = session or SessionLocal()
    try:
        group = db.query(WecomGroup).filter(WecomGroup.chat_id == chat_id).first()
        return group.project_id if group else ""
    finally:
        if own:
            db.close()


def get_or_create_group(
    chat_id: str,
    group_name: str,
    first_msg_time: int,
    project_id: str = "",
    session: Session | None = None,
) -> WecomGroup:
    """返回已存在的群；不存在则创建并返回（修复原实现新建分支返回 None 的问题）。"""
    own = session is None
    db = session or SessionLocal()
    try:
        group = db.query(WecomGroup).filter(WecomGroup.chat_id == chat_id).first()
        if group is not None:
            if project_id and not group.project_id:
                group.project_id = project_id
                db.commit()
                db.refresh(group)
            return group
        group = WecomGroup(
            chat_id=chat_id,
            group_name=group_name or chat_id,
            first_msg_time=int(first_msg_time or 0),
            project_id=project_id or "",
        )
        db.add(group)
        db.commit()
        db.refresh(group)
        return group
    finally:
        if own:
            db.close()


def save_message(
    msg_id: str,
    chat_id: str,
    sender: str,
    msg_type: str,
    content: str,
    create_time: int,
    sdkfileid: str = "",
    raw_data: dict | str | None = None,
    project_id: str = "",
    filename: str = "",
    file_path: str = "",
    session: Session | None = None,
) -> bool:
    """保存一条消息（按 msg_id 去重）；返回 True 表示新插入。"""
    own = session is None
    db = session or SessionLocal()
    try:
        exists = db.query(WecomMessage.id).filter(WecomMessage.msg_id == msg_id).first()
        if exists:
            return False
        if not project_id and chat_id:
            project_id = get_group_project(chat_id, session=db)
        if isinstance(raw_data, (dict, list)):
            raw_text = json.dumps(raw_data, ensure_ascii=False)
        else:
            raw_text = raw_data or ""
        db.add(WecomMessage(
            msg_id=msg_id,
            chat_id=chat_id,
            sender=sender,
            msg_type=msg_type,
            content=content,
            create_time=int(create_time or 0),
            project_id=project_id or "",
            sdkfileid=sdkfileid or "",
            filename=filename or "",
            file_path=file_path or "",
            raw_data=raw_text,
        ))
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        if own:
            db.close()


def update_message_file_path(msg_id: str, file_path: str, session: Session | None = None) -> None:
    own = session is None
    db = session or SessionLocal()
    try:
        row = db.query(WecomMessage).filter(WecomMessage.msg_id == msg_id).first()
        if row is not None:
            row.file_path = file_path
            db.commit()
    finally:
        if own:
            db.close()


def list_projects(session: Session | None = None) -> list[dict]:
    """本地已知的项目列表（来自群绑定）。"""
    own = session is None
    db = session or SessionLocal()
    try:
        rows = (
            db.query(WecomGroup.project_id)
            .filter(WecomGroup.project_id != "")
            .distinct()
            .all()
        )
        return [{"id": pid, "name": pid} for (pid,) in rows]
    finally:
        if own:
            db.close()


def count_messages(session: Session | None = None) -> int:
    own = session is None
    db = session or SessionLocal()
    try:
        return db.query(WecomMessage).count()
    finally:
        if own:
            db.close()
