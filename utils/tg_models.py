"""Isolated Telegram portal records; no changes to payments or native-app visibility."""
from datetime import datetime, timezone
from sqlalchemy import BigInteger, Boolean, DateTime, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class PortalBase(DeclarativeBase):
    pass


class Account(PortalBase):
    __tablename__ = 'tgportal_accounts'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    name: Mapped[str] = mapped_column(String(80), default='')
    adult_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    banned_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Session(PortalBase):
    __tablename__ = 'tgportal_sessions'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class Profile(PortalBase):
    __tablename__ = 'tgportal_profiles'
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(32), unique=True)
    alias: Mapped[str] = mapped_column(String(40))
    age: Mapped[int] = mapped_column(Integer)
    city: Mapped[str] = mapped_column(String(80))
    province: Mapped[str] = mapped_column(String(2), index=True)
    bio: Mapped[str] = mapped_column(String(500), default='')
    interests: Mapped[str] = mapped_column(String(300), default='')
    goal: Mapped[str] = mapped_column(String(10), default='friends')
    gender: Mapped[str] = mapped_column(String(10), default='private')
    seeking: Mapped[str] = mapped_column(String(50), default='any')
    min_age: Mapped[int] = mapped_column(Integer, default=18)
    max_age: Mapped[int] = mapped_column(Integer, default=99)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    photo: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    has_photo: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Choice(PortalBase):
    __tablename__ = 'tgportal_choices'
    src: Mapped[int] = mapped_column(Integer, primary_key=True)
    dst: Mapped[int] = mapped_column(Integer, primary_key=True)
    liked: Mapped[bool] = mapped_column(Boolean)


class Conversation(PortalBase):
    __tablename__ = 'tgportal_conversations'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    a: Mapped[int] = mapped_column(Integer, index=True)
    b: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(12))
    pair_key: Mapped[str | None] = mapped_column(String(80), unique=True, nullable=True)
    topic: Mapped[str] = mapped_column(String(40), default='')
    accepted_a: Mapped[bool] = mapped_column(Boolean, default=False)
    accepted_b: Mapped[bool] = mapped_column(Boolean, default=False)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Active(PortalBase):
    __tablename__ = 'tgportal_active_anonymous'
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(32), index=True)


class Queue(PortalBase):
    __tablename__ = 'tgportal_queue'
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic: Mapped[str] = mapped_column(String(40), index=True)
    province: Mapped[str] = mapped_column(String(2), default='')
    touched_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Message(PortalBase):
    __tablename__ = 'tgportal_messages'
    __table_args__ = (UniqueConstraint('conversation_id', 'sender', 'nonce', name='uq_tgportal_message_nonce'),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(32), index=True)
    sender: Mapped[int] = mapped_column(Integer)
    nonce: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Block(PortalBase):
    __tablename__ = 'tgportal_blocks'
    src: Mapped[int] = mapped_column(Integer, primary_key=True)
    dst: Mapped[int] = mapped_column(Integer, primary_key=True)


class Report(PortalBase):
    __tablename__ = 'tgportal_reports'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reporter: Mapped[int] = mapped_column(Integer)
    target: Mapped[int] = mapped_column(Integer, index=True)
    reason: Mapped[str] = mapped_column(String(500))
    evidence: Mapped[str] = mapped_column(Text, default='[]')
    state: Mapped[str] = mapped_column(String(20), default='open')
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Saved(PortalBase):
    __tablename__ = 'tgportal_saved'
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    payload: Mapped[str] = mapped_column(Text)


class Ban(PortalBase):
    __tablename__ = 'tgportal_bans'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    until: Mapped[datetime] = mapped_column(DateTime)


class Meetup(PortalBase):
    __tablename__ = 'tgportal_meetups'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    host: Mapped[int] = mapped_column(Integer, index=True)
    event_key: Mapped[str] = mapped_column(String(120), index=True)
    title: Mapped[str] = mapped_column(String(180))
    url: Mapped[str] = mapped_column(String(2000), default='')
    city: Mapped[str] = mapped_column(String(80))
    province: Mapped[str] = mapped_column(String(2), index=True)
    starts: Mapped[str] = mapped_column(String(10))
    ends: Mapped[str] = mapped_column(String(10))
    when: Mapped[str] = mapped_column(String(20), default='')
    meeting: Mapped[str] = mapped_column(String(140), default='')
    note: Mapped[str] = mapped_column(String(500), default='')
    capacity: Mapped[int] = mapped_column(Integer, default=4)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class MeetupRequest(PortalBase):
    __tablename__ = 'tgportal_meetup_requests'
    meetup_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(String(12), default='pending')
    conversation_id: Mapped[str | None] = mapped_column(String(32), nullable=True)


class ChatContext(PortalBase):
    __tablename__ = 'tgportal_chat_contexts'
    conversation_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    meetup_id: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(180))
    url: Mapped[str] = mapped_column(String(2000), default='')


class ReadReceipt(PortalBase):
    __tablename__ = 'tgportal_reads'
    conversation_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_id: Mapped[int] = mapped_column(Integer, default=0)


class EventInterest(PortalBase):
    __tablename__ = "tgportal_event_interests"
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_key: Mapped[str] = mapped_column(String(120), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    note: Mapped[str] = mapped_column(String(500), default="")
    state: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
