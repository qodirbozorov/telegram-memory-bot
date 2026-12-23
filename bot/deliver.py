"""Send Claude's answer and the files it made to Telegram."""
from __future__ import annotations

import io
import logging
from pathlib import Path

from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InputMediaPhoto, InputRichMessage, Message
from PIL import Image

from . import md

log = logging.getLogger(__name__)
CAPTION_LIMIT = 900  # Telegram allows 1024


async def text(m: Message, answer: str, reply: bool = True) -> None:
    """Rich message -> HTML message -> plain text: the first one Telegram accepts."""
    reply = reply and m.chat.type != ChatType.PRIVATE
    if md.needs_rich(answer) and len(answer) <= md.RICH_LIMIT:
        try:
            rich = InputRichMessage(markdown=md.to_rich(answer))
            await (m.reply_rich(rich) if reply else m.answer_rich(rich))
            log.info("Sent as a rich message (%d chars).", len(answer))
            return
        except TelegramBadRequest as e:
            log.warning("Rich message refused, using HTML: %s", e.message)
    for i, part in enumerate(md.split(answer)):
        send = m.reply if reply and i == 0 else m.answer
        try:
            await send(md.to_html(part), parse_mode="HTML")
        except TelegramBadRequest as e:
            log.warning("HTML refused, using plain text: %s", e.message)
            await send(part)


def _is_photo(name: str, raw: bytes) -> bool:
    """Telegram takes a picture as a photo up to 10 MB, width + height 10000, and sides at most 20:1."""
    if Path(name).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"} or len(raw) > 10_000_000:
        return False
    try:
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
    except Exception:  # noqa: BLE001
        return False
    return w + h <= 10_000 and max(w, h) <= 20 * min(w, h)


async def everything(m: Message, answer: str, files: list[tuple[str, bytes]], send_text: bool = True) -> list[str]:
    """Send the answer with the files. Returns the names of the files that were really sent."""
    if not files:
        if send_text:
            await text(m, answer)
        return []
    caption = None
    if send_text and answer:
        if len(answer) <= CAPTION_LIMIT and not md.needs_rich(answer):
            caption = answer
        else:
            await text(m, answer)

    photos = [f for f in files if _is_photo(*f)]
    others = [f for f in files if f not in photos]
    sent: list[str] = []

    async def attempt(names: list[str], send) -> None:
        """send(caption, parse_mode); the caption goes with the first file that is sent."""
        nonlocal caption
        try:
            try:
                await send(md.to_html(caption) if caption else None, "HTML" if caption else None)
            except TelegramBadRequest as e:
                if not caption or "parse" not in e.message.lower():
                    raise
                await send(caption, None)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the rest
            log.warning("Could not send %s: %s", ", ".join(names), e)
            return
        caption = None
        sent.extend(names)

    for i in range(0, len(photos), 10):
        group = photos[i:i + 10]
        if len(group) == 1:
            name, raw = group[0]
            await attempt([name], lambda c, p, n=name, r=raw: m.answer_photo(
                BufferedInputFile(r, filename=n), caption=c, parse_mode=p))
        else:
            await attempt([n for n, _ in group], lambda c, p, g=group: m.answer_media_group([
                InputMediaPhoto(media=BufferedInputFile(r, filename=n), caption=c if k == 0 else None,
                                parse_mode=p if k == 0 else None) for k, (n, r) in enumerate(g)]))
    for name, raw in others:
        ext = Path(name).suffix.lower()
        method = {".gif": m.answer_animation, ".mp4": m.answer_video, ".mp3": m.answer_audio,
                  ".m4a": m.answer_audio}.get(ext, m.answer_document)
        await attempt([name], lambda c, p, n=name, r=raw, f=method: f(
            BufferedInputFile(r, filename=n), caption=c, parse_mode=p))
    if caption:  # nothing could be sent, so the text still has to go
        await text(m, caption)
    if len(sent) < len(files):
        await m.answer("Ba'zi fayllarni yubora olmadim.")
    return sent
