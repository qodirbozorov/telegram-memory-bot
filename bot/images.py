"""Pictures from Telegram -> image blocks for Claude.

Only Telegram's file ids are stored (table message_images). The picture itself is downloaded again
when it is needed, so follow-up questions about it still work after a restart.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
from collections import OrderedDict
from dataclasses import dataclass

from aiogram import Bot
from aiogram.types import Message
from PIL import Image, ImageOps
from sqlalchemy import select

from .db import MessageImage, Session

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 20_000_000   # Telegram's own download limit for bots
MAX_SIDE = 2000               # longest side in pixels; larger pictures are scaled down
MAX_SEND_BYTES = 3_000_000    # above this the picture is re-saved as JPEG
MAX_PER_MESSAGE = 10          # a Telegram album has at most 10
HISTORY_IMAGES = 3            # earlier pictures sent again, so follow-up questions work
HISTORY_WINDOW = 10           # ...if they are within this many latest messages
_CACHE_SIZE = 16
_API_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}

_cache: OrderedDict[str, dict] = OrderedDict()


@dataclass(frozen=True)
class ImageRef:
    file_id: str
    unique_id: str  # the same picture has the same unique_id in every message
    size: int = 0


def ref_of(m: Message | None) -> ImageRef | None:
    """The picture in a message: a photo, or a picture sent as a file."""
    if m is None:
        return None
    if m.photo:
        p = m.photo[-1]  # Telegram lists the sizes from small to large
        return ImageRef(p.file_id, p.file_unique_id, p.file_size or 0)
    d = m.document
    if d and (d.mime_type or "").startswith("image/"):
        return ImageRef(d.file_id, d.file_unique_id, d.file_size or 0)
    return None


def is_image(m: Message) -> bool:
    """A picture meant as a normal message (a caption starting with / is a command)."""
    return ref_of(m) is not None and not (m.caption or "").lstrip().startswith("/")


def _to_block(raw: bytes) -> dict:
    """Check the file really is a picture, turn it upright, shrink it if needed, and encode it."""
    with Image.open(io.BytesIO(raw)) as im:
        media_type = _API_TYPES.get(im.format or "")
        rotated = im.getexif().get(0x0112, 1) != 1
        if not media_type or rotated or max(im.size) > MAX_SIDE or len(raw) > MAX_SEND_BYTES:
            im.draft("RGB", (MAX_SIDE, MAX_SIDE))  # cheaper decoding of very large JPEGs
            pic = ImageOps.exif_transpose(im)
            pic.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            if pic.mode in {"RGBA", "LA", "P", "PA"}:
                pic = pic.convert("RGBA")
                white = Image.new("RGB", pic.size, "white")
                white.paste(pic, mask=pic.getchannel("A"))
                pic = white
            buf = io.BytesIO()
            pic.convert("RGB").save(buf, "JPEG", quality=90)
            raw, media_type = buf.getvalue(), "image/jpeg"
        else:
            im.load()  # raises if the file is damaged
    return {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                        "data": base64.standard_b64encode(raw).decode()}}


async def load(bot: Bot, ref: ImageRef) -> dict | None:
    """Download one picture and return its image block, or None if it can't be read."""
    if ref.unique_id in _cache:
        _cache.move_to_end(ref.unique_id)
        return _cache[ref.unique_id]
    if ref.size > MAX_FILE_BYTES:
        return None
    try:
        buf = await bot.download(ref.file_id)
        block = await asyncio.to_thread(_to_block, buf.read())
    except Exception as e:  # noqa: BLE001 - an unreadable picture must not stop the reply
        log.warning("Could not read a picture: %s", type(e).__name__)
        return None
    _cache[ref.unique_id] = block
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return block


async def save_refs(message_id: int, chat_id: int, refs: list[ImageRef]) -> None:
    if not refs:
        return
    async with Session() as s:
        s.add_all([MessageImage(message_id=message_id, chat_id=chat_id, file_id=r.file_id,
                                unique_id=r.unique_id, size=r.size) for r in refs])
        await s.commit()


async def blocks_for(bot: Bot, history_ids: list[int], current_id: int) -> dict[int, list[dict]]:
    """Image blocks per stored message: everything in the current one plus a few recent earlier ones."""
    ids = list(dict.fromkeys([*history_ids[-HISTORY_WINDOW:], current_id]))
    async with Session() as s:
        rows = (await s.execute(
            select(MessageImage).where(MessageImage.message_id.in_(ids)).order_by(MessageImage.id)
        )).scalars().all()
    chosen = [r for r in rows if r.message_id == current_id][:MAX_PER_MESSAGE]
    seen = {r.unique_id for r in chosen}
    earlier = 0
    for r in reversed(rows):
        if earlier >= HISTORY_IMAGES:
            break
        if r.message_id == current_id or r.unique_id in seen:
            continue
        seen.add(r.unique_id)
        chosen.append(r)
        earlier += 1
    chosen.sort(key=lambda r: r.id)
    blocks = await asyncio.gather(*(load(bot, ImageRef(r.file_id, r.unique_id, r.size)) for r in chosen))
    out: dict[int, list[dict]] = {}
    for r, block in zip(chosen, blocks):
        if block:
            out.setdefault(r.message_id, []).append(block)
    return out
