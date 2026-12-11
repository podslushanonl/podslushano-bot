"""Журнал рабочих чатов команды («Авторы», «Задачи»).

Бот только читает: сохраняет сообщения из разрешённых групп в таблицу
team_chat_messages и пишет одну строку `TEAMLOG {json}` в лог сервиса, чтобы
задачи из чатов можно было разбирать снаружи. Ничего не отвечает в чат и не
мешает остальным обработчикам: middleware всегда передаёт сообщение дальше.

Какие чаты писать — переменная TEAM_LOG_CHAT_IDS (id через запятую).
Пока она пустая, бот только раз в запуск пишет в лог `TEAMLOG_DISCOVER` с id и
названием каждой группы, где он видит сообщения, — без текста сообщений.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Dispatcher
from aiogram.types import Message
from sqlalchemy import BigInteger, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.models import Base

log = logging.getLogger("team_chat_log")

_GROUP_TYPES = {"group", "supergroup"}
_MAX_TEXT = 4000


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TeamChatMessage(Base):
    __tablename__ = "team_chat_messages"
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_team_chat_message"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    chat_title: Mapped[str] = mapped_column(String(255), default="")
    message_id: Mapped[int] = mapped_column(BigInteger)
    thread_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    from_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    from_name: Mapped[str] = mapped_column(String(255), default="")
    from_username: Mapped[str] = mapped_column(String(100), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reply_to_text: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(30), default="text")
    link: Mapped[str] = mapped_column(String(255), default="")


def allowed_chat_ids() -> set[int]:
    ids: set[int] = set()
    for part in os.getenv("TEAM_LOG_CHAT_IDS", "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def message_link(message: Message) -> str:
    chat = message.chat
    if chat.username:
        return f"https://t.me/{chat.username}/{message.message_id}"
    cid = str(chat.id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message.message_id}"
    return ""


def _kind(message: Message) -> str:
    for attr in ("photo", "video", "document", "voice", "video_note", "audio", "sticker", "animation", "poll"):
        if getattr(message, attr, None):
            return attr
    return "text"


def build_record(message: Message) -> dict:
    user = message.from_user
    reply = message.reply_to_message
    sent = message.date
    if sent is not None and sent.tzinfo is not None:
        sent = sent.astimezone(timezone.utc).replace(tzinfo=None)
    text = (message.text or message.caption or "")[:_MAX_TEXT]
    reply_text = ""
    if reply is not None:
        reply_text = (reply.text or reply.caption or "")[:500]
    return {
        "chat_id": message.chat.id,
        "chat_title": (message.chat.title or "")[:255],
        "message_id": message.message_id,
        "thread_id": message.message_thread_id,
        "sent_at": sent or _utcnow(),
        "from_id": user.id if user else None,
        "from_name": (user.full_name if user else (message.sender_chat.title if message.sender_chat else ""))[:255],
        "from_username": ((user.username or "") if user else "")[:100],
        "text": text,
        "reply_to_message_id": reply.message_id if reply is not None else None,
        "reply_to_text": reply_text,
        "kind": _kind(message),
        "link": message_link(message),
    }


async def _store(record: dict) -> None:
    from database.db import get_session

    async with get_session() as session:
        session.add(TeamChatMessage(**record))
        await session.commit()


class TeamChatLogMiddleware(BaseMiddleware):
    def __init__(self) -> None:
        self._discovered: set[int] = set()

    async def __call__(
        self,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        try:
            if isinstance(event, Message) and event.chat.type in _GROUP_TYPES:
                allowed = allowed_chat_ids()
                if event.chat.id in allowed:
                    record = build_record(event)
                    line = dict(record, sent_at=record["sent_at"].strftime("%Y-%m-%dT%H:%M:%SZ"))
                    log.info("TEAMLOG %s", json.dumps(line, ensure_ascii=False))
                    try:
                        await _store(record)
                    except Exception:  # дубликат или сбой базы не должен ломать бота
                        log.warning("TEAMLOG_DB_FAIL chat=%s msg=%s", event.chat.id, event.message_id)
                elif event.chat.id not in self._discovered:
                    self._discovered.add(event.chat.id)
                    log.info(
                        "TEAMLOG_DISCOVER %s",
                        json.dumps({"chat_id": event.chat.id, "title": event.chat.title or ""}, ensure_ascii=False),
                    )
        except Exception:
            log.exception("TEAMLOG middleware error")
        return await handler(event, data)


def install(dp: Dispatcher) -> None:
    """Подключить журнал. Ставится первым outer-middleware сообщений."""
    dp.message.outer_middleware(TeamChatLogMiddleware())
