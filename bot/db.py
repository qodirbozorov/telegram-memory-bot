"""Database: Postgres (Supabase / Neon / any) or a local SQLite file. Same code for both."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .config import ROOT, settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Fact(Base):
    """One long-term memory line.

    scope: "owner"        -> a fact about the owner (used everywhere unless private)
           "chat:<id>"    -> something learned inside one group
           "user:<id>"    -> a fact about another person
    """

    __tablename__ = "facts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(64), default="owner", index=True)
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(32), default="chat")  # import | chat | manual
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)  # always sent to Claude
    private: Mapped[bool] = mapped_column(Boolean, default=False)  # only used in your private chat
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatMessage(Base):
    """Short-term history per chat, so the bot follows the conversation."""

    __tablename__ = "chat_messages"
    __table_args__ = (Index("ix_chat_messages_chat_id_id", "chat_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    user_id: Mapped[int] = mapped_column(BigInteger, default=0)
    author: Mapped[str] = mapped_column(String(128), default="")
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MessageMedia(Base):
    """A photo, sticker, video or file in a stored chat message (Telegram's file id, not the file itself)."""

    __tablename__ = "message_media"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(Integer, index=True)  # ChatMessage.id
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # see bot/media.py
    file_id: Mapped[str] = mapped_column(Text)
    unique_id: Mapped[str] = mapped_column(String(128), default="")
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    duration: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(256), default="")
    mime: Mapped[str] = mapped_column(String(128), default="")


class TgMessage(Base):
    """Messages from the owner's own Telegram account (userbot sync)."""

    __tablename__ = "tg_messages"
    __table_args__ = (
        UniqueConstraint("chat_id", "msg_id", name="uq_tg_messages_chat_msg"),
        Index("ix_tg_messages_date", "date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    msg_id: Mapped[int] = mapped_column(BigInteger)
    chat_title: Mapped[str] = mapped_column(String(256), default="")
    chat_type: Mapped[str] = mapped_column(String(16), default="")  # private | group | channel
    sender_id: Mapped[int] = mapped_column(BigInteger, default=0)
    sender_name: Mapped[str] = mapped_column(String(256), default="")
    outgoing: Mapped[bool] = mapped_column(Boolean, default=False)
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    text: Mapped[str] = mapped_column(Text, default="")


class BotSetting(Base):
    """Small key/value settings the owner changes from Telegram (voice mode, chosen voice)."""

    __tablename__ = "bot_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


def _build_engine() -> AsyncEngine:
    url = settings.database_url
    if not url:
        (ROOT / "data").mkdir(exist_ok=True)
        return create_async_engine(f"sqlite+aiosqlite:///{ROOT / 'data' / 'memory.db'}")

    if url.startswith("sqlite"):
        if "+aiosqlite" not in url:
            url = url.replace("sqlite://", "sqlite+aiosqlite://", 1)
        return create_async_engine(url)

    # Postgres. Accept the plain "postgresql://..." string Supabase/Neon give you.
    parts = urlsplit(url)
    scheme = "postgresql+asyncpg"
    query = dict(parse_qsl(parts.query))
    # asyncpg does not understand libpq options like sslmode; translate them.
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    host = parts.hostname or ""
    local = host in {"localhost", "127.0.0.1", "::1", ""}
    connect_args: dict = {
        # Needed for Supabase's pooler (port 6543) and harmless elsewhere.
        "statement_cache_size": 0,
    }
    if sslmode in {"require", "verify-ca", "verify-full"} or (sslmode is None and not local):
        connect_args["ssl"] = "require"
    query["prepared_statement_cache_size"] = "0"
    clean = urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return create_async_engine(clean, connect_args=connect_args, pool_pre_ping=True, pool_size=5)


engine = _build_engine()
Session = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_setting(key: str, default: str = "") -> str:
    async with Session() as s:
        row = await s.get(BotSetting, key)
    return row.value if row else default


async def set_setting(key: str, value: str) -> None:
    async with Session() as s:
        row = await s.get(BotSetting, key)
        if row:
            row.value = value
        else:
            s.add(BotSetting(key=key, value=value))
        await s.commit()


async def save_tg_messages(rows: list[dict]) -> int:
    """Insert synced messages, skipping ones already stored. Returns how many were new."""
    if not rows:
        return 0
    if engine.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
        stmt = insert(TgMessage).values(rows).on_conflict_do_nothing(index_elements=["chat_id", "msg_id"])
    else:
        from sqlalchemy.dialects.sqlite import insert
        stmt = insert(TgMessage).values(rows).on_conflict_do_nothing(index_elements=["chat_id", "msg_id"])
    async with Session() as s:
        res = await s.execute(stmt)
        await s.commit()
    return max(res.rowcount or 0, 0)
