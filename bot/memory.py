"""Long-term memory: store facts, pick the relevant ones for each message, keep chat history."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select

from .config import settings
from .db import ChatMessage, Fact, MessageMedia, Session, utcnow

APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "`": "'", "ʻ": "'", "ʼ": "'", "´": "'"})
WORD = re.compile(r"[\w']+", re.UNICODE)
STOP = {
    # uzbek
    "va", "bu", "u", "men", "sen", "siz", "biz", "ular", "bilan", "uchun", "ham", "yoki", "lekin",
    "nima", "qanday", "qachon", "qayer", "kim", "bor", "yo'q", "edi", "emas", "shu", "bir", "endi",
    "mening", "menga", "meni", "sizga", "kerak", "qil", "qilib", "bo'ladi", "bo'lsa",
    # english
    "the", "and", "for", "you", "with", "that", "this", "what", "how", "are", "was", "his", "her",
    "about", "have", "has", "can", "not", "but", "from", "they", "who", "when", "where", "why",
    # russian
    "и", "в", "на", "не", "что", "как", "это", "мне", "меня", "для", "или", "но", "с", "по",
}


def normalize(text: str) -> str:
    return " ".join(text.translate(APOSTROPHES).lower().split())


def stems(text: str) -> set[str]:
    """Cheap stemming that works for Uzbek suffixes: keep the first 5 letters of each word."""
    out = set()
    for w in WORD.findall(normalize(text)):
        w = w.strip("'")
        if len(w) < 3 or w in STOP or w.isdigit():
            continue
        out.add(w[:5])
    return out


@dataclass
class FactView:
    id: int
    scope: str
    content: str
    pinned: bool
    private: bool
    updated_at: datetime


class MemoryStore:
    """Facts are cached in RAM (a few thousand lines is tiny) and written through to the DB."""

    def __init__(self) -> None:
        self._facts: dict[int, FactView] = {}
        self._stems: dict[int, set[str]] = {}
        self._loaded = False

    # ---------- loading ----------
    async def load(self) -> None:
        async with Session() as s:
            rows = (await s.execute(select(Fact))).scalars().all()
        self._facts = {r.id: self._view(r) for r in rows}
        self._stems = {i: stems(f.content) for i, f in self._facts.items()}
        self._loaded = True

    @staticmethod
    def _view(r: Fact) -> FactView:
        ts = r.updated_at or utcnow()
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return FactView(r.id, r.scope, r.content, bool(r.pinned), bool(r.private), ts)

    def count(self) -> int:
        return len(self._facts)

    def all(self) -> list[FactView]:
        return sorted(self._facts.values(), key=lambda f: f.id)

    def get(self, fact_id: int) -> FactView | None:
        return self._facts.get(fact_id)

    # ---------- writing ----------
    async def add(
        self, content: str, scope: str = "owner", source: str = "chat",
        pinned: bool = False, private: bool = False,
    ) -> FactView | None:
        content = " ".join(content.split())[:1000]
        if len(content) < 3:
            return None
        key = normalize(content)
        for f in self._facts.values():
            if f.scope == scope and normalize(f.content) == key:
                return None  # already known
        async with Session() as s:
            row = Fact(scope=scope, content=content, source=source, pinned=pinned, private=private)
            s.add(row)
            await s.commit()
            await s.refresh(row)
        view = self._view(row)
        self._facts[row.id] = view
        self._stems[row.id] = stems(content)
        return view

    async def update(self, fact_id: int, content: str | None = None, *,
                     pinned: bool | None = None, private: bool | None = None) -> FactView | None:
        async with Session() as s:
            row = await s.get(Fact, fact_id)
            if row is None:
                return None
            if content:
                row.content = " ".join(content.split())[:1000]
            if pinned is not None:
                row.pinned = pinned
            if private is not None:
                row.private = private
            row.updated_at = utcnow()
            await s.commit()
            await s.refresh(row)
        view = self._view(row)
        self._facts[fact_id] = view
        self._stems[fact_id] = stems(view.content)
        return view

    async def forget(self, fact_id: int) -> bool:
        async with Session() as s:
            res = await s.execute(delete(Fact).where(Fact.id == fact_id))
            await s.commit()
        self._facts.pop(fact_id, None)
        self._stems.pop(fact_id, None)
        return res.rowcount > 0

    # ---------- retrieval ----------
    def visible(self, *, chat_id: int, is_private: bool, speaker_id: int,
                participant_ids: set[int]) -> list[FactView]:
        owner_dm = is_private and speaker_id == settings.owner_id
        out = []
        for f in self._facts.values():
            if owner_dm:
                out.append(f)
                continue
            if f.private:
                continue
            if f.scope == "owner":
                if is_private or settings.owner_memory_in_groups:
                    out.append(f)
            elif f.scope == f"chat:{chat_id}":
                out.append(f)
            elif f.scope.startswith("user:"):
                try:
                    uid = int(f.scope.split(":", 1)[1])
                except ValueError:
                    continue
                if uid == speaker_id or uid in participant_ids:
                    out.append(f)
        return out

    def relevant(self, query: str, candidates: list[FactView], limit: int | None = None) -> list[FactView]:
        """Pinned facts first, then facts sharing words with the conversation, then the newest ones."""
        limit = limit or settings.facts_per_prompt
        q = stems(query)
        pinned = [f for f in candidates if f.pinned]
        scored = []
        for f in candidates:
            if f.pinned:
                continue
            overlap = len(q & self._stems.get(f.id, set()))
            if overlap:
                scored.append((overlap, f.updated_at, f))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        chosen = pinned[: limit // 2] + [f for _, _, f in scored]
        chosen = chosen[:limit]
        if len(chosen) < limit:
            have = {f.id for f in chosen}
            recent = sorted((f for f in candidates if f.id not in have),
                            key=lambda f: f.updated_at, reverse=True)
            chosen += recent[: max(0, min(10, limit - len(chosen)))]
        return chosen


# ---------- short-term chat history ----------
async def save_message(chat_id: int, user_id: int, author: str, role: str, text: str) -> int:
    async with Session() as s:
        row = ChatMessage(chat_id=chat_id, user_id=user_id, author=author[:128], role=role, text=text[:8000])
        s.add(row)
        await s.commit()
    return row.id


async def recent_messages(chat_id: int, limit: int | None = None) -> list[ChatMessage]:
    limit = limit or settings.history_messages
    async with Session() as s:
        rows = (await s.execute(
            select(ChatMessage).where(ChatMessage.chat_id == chat_id)
            .order_by(ChatMessage.id.desc()).limit(limit)
        )).scalars().all()
    return list(reversed(rows))


async def prune_history(chat_id: int, keep: int = 300) -> None:
    async with Session() as s:
        ids = (await s.execute(
            select(ChatMessage.id).where(ChatMessage.chat_id == chat_id)
            .order_by(ChatMessage.id.desc()).offset(keep).limit(1)
        )).scalars().first()
        if ids:
            await s.execute(delete(ChatMessage).where(ChatMessage.chat_id == chat_id, ChatMessage.id <= ids))
            await s.execute(delete(MessageMedia).where(MessageMedia.chat_id == chat_id,
                                                       MessageMedia.message_id <= ids))
            await s.commit()


async def clear_history(chat_id: int) -> None:
    async with Session() as s:
        await s.execute(delete(ChatMessage).where(ChatMessage.chat_id == chat_id))
        await s.execute(delete(MessageMedia).where(MessageMedia.chat_id == chat_id))
        await s.commit()


memory = MemoryStore()


async def owner_style_examples(limit: int = 8) -> list[str]:
    """A few of the owner's own recent typed messages, used only as a tone/length reference."""
    if not settings.owner_id:
        return []
    async with Session() as s:
        rows = (await s.execute(
            select(ChatMessage.text).where(ChatMessage.user_id == settings.owner_id, ChatMessage.role == "user")
            .order_by(ChatMessage.id.desc()).limit(60)
        )).scalars().all()
    out, seen = [], set()
    for t in rows:
        t = " ".join((t or "").split())
        if not (8 <= len(t) <= 220) or t.startswith(("/", "[")) or t.lower() in seen:
            continue
        seen.add(t.lower())
        out.append(t)
        if len(out) >= limit:
            break
    return list(reversed(out))
