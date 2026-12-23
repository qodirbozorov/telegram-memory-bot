"""People and groups (besides the owner) the bot may answer. Kept in the database (bot_settings)."""
from __future__ import annotations

import json
import logging

from .db import get_setting, set_setting

log = logging.getLogger(__name__)
KEY = "allowed"
# Each entry: {"id": int | None, "username": str | None, "title": str | None}
_entries: list[dict] = []


async def load() -> None:
    global _entries
    try:
        _entries = json.loads(await get_setting(KEY, "[]")) or []
    except ValueError:
        _entries = []


async def _save() -> None:
    await set_setting(KEY, json.dumps(_entries, ensure_ascii=False))


def parse(who: str) -> tuple[int | None, str | None]:
    """'@name', 'name' or 't.me/name' -> username; '123' or '-100123' -> id."""
    w = (who or "").strip().split("/")[-1].lstrip("@").strip()
    if not w:
        raise ValueError("empty")
    try:
        return int(w), None
    except ValueError:
        pass
    if not all(c.isalnum() or c == "_" for c in w) or len(w) < 4:
        raise ValueError("not a username or id")
    return None, w.lower()


def _find(uid: int | None, uname: str | None) -> dict | None:
    for e in _entries:
        if (uid is not None and e.get("id") == uid) or (uname and e.get("username") == uname):
            return e
    return None


async def allow(who: str) -> dict:
    uid, uname = parse(who)
    e = _find(uid, uname)
    if e:
        return e
    e = {"id": uid, "username": uname, "title": None}
    _entries.append(e)
    await _save()
    return e


async def allow_person(uid: int, uname: str | None, title: str) -> tuple[dict, bool]:
    """Add a person whose account is known. Returns (entry, was it new)."""
    uname = (uname or "").lower() or None
    e = _find(uid, uname)
    new = e is None
    if new:
        e = {}
        _entries.append(e)
    e.update(id=uid, username=uname, title=title or None)
    await _save()
    return e, new


async def deny(who: str) -> dict | None:
    uid, uname = parse(who)
    e = _find(uid, uname)
    if e:
        _entries.remove(e)
        await _save()
    return e


def entries() -> list[dict]:
    return [dict(e) for e in _entries]


def describe(e: dict) -> str:
    bits = []
    if e.get("title"):
        bits.append(e["title"])
    if e.get("username"):
        bits.append("@" + e["username"])
    bits.append(f"id {e['id']}" if e.get("id") is not None else "id hali noma'lum (birinchi yozganda aniqlanadi)")
    return ", ".join(bits)


def _match(obj) -> bool:
    if obj is None or not _entries:
        return False
    uname = (getattr(obj, "username", None) or "").lower() or None
    return _find(getattr(obj, "id", None), uname) is not None


def user_allowed(user) -> bool:
    return _match(user)


def chat_allowed(chat) -> bool:
    return _match(chat)


async def observe(user, chat) -> None:
    """Fill in the id (and a readable name) of an entry added by @username when that person or group writes."""
    changed = False
    for obj, title in ((user, getattr(user, "full_name", None)), (chat, getattr(chat, "title", None))):
        uname = (getattr(obj, "username", None) or "").lower() if obj else ""
        if not uname:
            continue
        for e in _entries:
            if e.get("username") == uname and (e.get("id") != obj.id or (title and e.get("title") != title)):
                e["id"], e["title"] = obj.id, title or e.get("title")
                changed = True
    if changed:
        await _save()
        log.info("Allowed list: filled in ids from new messages.")
