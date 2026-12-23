"""Replies from the owner's own Telegram account.

When the owner writes a message with @abduclaude or #abduclaude in any chat, Claude reads the few messages
around it and answers there from his account, as a reply to that message, under the heading "Claude".
People he allowed (/allow, also as a reply to their message in any chat) can call it the same way; they get
no facts about him and a limited number of answers an hour. Nobody else can make his account write anything.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from time import monotonic

from . import access, agent, deliver, md, media, tts
from .config import settings
from .db import get_setting
from .memory import memory
from .redact import hide

log = logging.getLogger(__name__)

HEADING = "Claude"
MAX_AGE = timedelta(minutes=5)  # an older message (after a restart) is not answered
CAPTION_LIMIT = 900
_done: OrderedDict[tuple[int, int], None] = OrderedDict()
_busy = asyncio.Semaphore(3)
_guest_calls: dict[int, deque[float]] = {}
COMMAND = re.compile(r"^/(allow|deny)(?:@(\w+))?$", re.IGNORECASE)

_words = "|".join(re.escape(w) for w in settings.account_triggers)
TRIGGER = re.compile(rf"(?<![\w@#/.])[@#](?:{_words})(?!\w)", re.IGNORECASE) if _words else None


async def is_on() -> bool:
    return (await get_setting("account_replies", "on")) != "off"


def is_answer(msg) -> bool:
    """One of Claude's own answers (sent from the owner's account)."""
    text = text_of(msg)
    return bool(msg.out) and (text == HEADING or text.startswith(HEADING + "\n"))


def calls(msg) -> bool:
    """Is this a fresh, not forwarded message that calls Claude? (Who wrote it is checked separately.)"""
    if not TRIGGER or msg.fwd_from or msg.via_bot_id or is_answer(msg):
        return False
    if msg.date and datetime.now(timezone.utc) - msg.date > MAX_AGE:
        return False
    return bool(TRIGGER.search(text_of(msg)))


def may_call(msg, sender) -> bool:
    """The owner himself, or a person (never a bot or a channel) he allowed."""
    from telethon.tl.types import User
    if msg.out:
        return True
    return isinstance(sender, User) and not sender.bot and access.user_allowed(sender)


async def command(msg, bot_name: str, name_of, tell_owner) -> bool:
    """The owner replied /allow or /deny to someone's message in one of his chats."""
    m = COMMAND.match(text_of(msg).strip()) if msg.out and not msg.fwd_from else None
    if not m or (m.group(2) and m.group(2).lower() != bot_name.lower()) or not msg.reply_to:
        return False
    from telethon.tl.types import User
    target = await msg.get_reply_message()
    who = await target.get_sender() if target is not None else None
    if not isinstance(who, User) or who.bot or who.is_self:
        await tell_owner("Bu xabar egasini qo'sha olmadim: u odam emas (bot, kanal yoki anonim admin) yoki o'zingiz.")
        return True
    name = name_of(who) or str(who.id)
    if m.group(1).lower() == "allow":
        _, new = await access.allow_person(who.id, who.username, name)
        words = " yoki ".join(f"#{w}" for w in settings.account_triggers)
        await tell_owner((f"{name} qo'shildi." if new else f"{name} allaqachon ro'yxatda.")
                         + f" Umumiy chatlaringizda {words} yozsa, akkauntingizdan javob beraman, menga yozsa, o'zim "
                         "javob beraman. Olib tashlash: xabariga reply qilib /deny yozing.")
    else:
        gone = await access.deny(str(who.id)) or (await access.deny(who.username) if who.username else None)
        await tell_owner(f"{name} ro'yxatdan olib tashlandi." if gone else f"{name} ro'yxatda yo'q edi.")
    return True


def _within_limit(user_id: int) -> bool:
    """At most ACCOUNT_GUEST_LIMIT answers an hour for each allowed person."""
    times = _guest_calls.setdefault(user_id, deque())
    while times and monotonic() - times[0] > 3600:
        times.popleft()
    if len(times) >= settings.account_guest_limit:
        return False
    times.append(monotonic())
    return True


# ---------------- reading the chat ----------------
def text_of(msg) -> str:
    """The text of a message, also of a rich message (tables and headings live in blocks)."""
    if msg.message:
        return msg.message
    rich = getattr(msg, "rich_message", None)
    if not rich:
        return ""
    lines: list[str] = []

    def words(o) -> str:
        if isinstance(o, str):
            return o
        if isinstance(o, list):
            return "".join(words(x) for x in o)
        if isinstance(o, dict):
            return words(o.get("text")) or words(o.get("texts") or [])
        return ""

    def walk(o) -> None:
        if isinstance(o, list):
            for x in o:
                walk(x)
        elif isinstance(o, dict):
            if "cells" in o:
                lines.append(" | ".join(words(c.get("text")) for c in o["cells"] if isinstance(c, dict)))
                return
            line = words(o.get("text"))
            if line:
                lines.append(line)
            for k in ("title", "rows", "items", "blocks", "caption"):
                if o.get(k):
                    walk(o[k])

    walk(rich.to_dict().get("blocks") or [])
    return "\n".join(x for x in lines if x.strip())[:6000]


def ref_of(msg) -> media.Ref | None:
    f = msg.file
    if not f or getattr(msg, "web_preview", None):
        return None
    mime = f.mime_type or ""
    if msg.photo:
        kind = "photo"
    elif msg.sticker:
        kind = {"application/x-tgsticker": "sticker_tgs", "video/webm": "sticker_video"}.get(mime, "sticker")
    elif msg.video_note:
        kind = "round"
    elif msg.gif:
        kind = "gif"
    elif msg.voice:
        kind = "voice"
    elif msg.video or mime.startswith("video/"):
        kind = "video"
    elif msg.audio:
        kind = "audio"
    else:
        kind = "photo" if mime.startswith("image/") else "file"
    name = (f.emoji or "") if kind.startswith("sticker") else (f.name or "")
    inner = msg.photo or msg.document
    return media.Ref(kind, str(msg.id), f"acc{getattr(inner, 'id', msg.id)}", f.size or 0,
                     int(f.duration or 0), name, mime)


class Files:
    """Lets media.py download from the owner's account the way it does from the bot."""

    def __init__(self, client, msgs) -> None:
        self.client = client
        self.msgs = {str(m.id): m for m in msgs}

    async def download(self, file_id: str) -> io.BytesIO:
        raw = await self.client.download_media(self.msgs[file_id], file=bytes)
        if not raw:
            raise ValueError("empty file")
        return io.BytesIO(raw)


async def _around(client, msg) -> tuple[list, list, object | None]:
    """(messages before, messages after, the message this one replies to), without service messages."""
    n = settings.account_context
    head = msg.reply_to
    only = {}
    if head and getattr(head, "forum_topic", False):  # stay inside the same topic of a forum
        only["reply_to"] = head.reply_to_top_id or head.reply_to_msg_id
    before = [m async for m in client.iter_messages(msg.chat_id, limit=n * 3, offset_id=msg.id, **only)]
    after = [m async for m in client.iter_messages(msg.chat_id, limit=n, min_id=msg.id, reverse=True, **only)]

    def real(ms: list) -> list:
        return [m for m in ms if m and not m.action and (text_of(m) or m.media)]

    before, after = list(reversed(real(before)[:n])), real(after)[:n]
    target = None
    if head and head.reply_to_msg_id and not (only and not head.reply_to_top_id):
        target = await msg.get_reply_message()
        if target is not None and target.action:
            target = None
    return before, after, target


async def _line(msg, source: Files, name_of, note: str = "", own: bool = False) -> tuple[str, list[dict]]:
    """One message as text for Claude, plus its pictures."""
    if is_answer(msg):
        who = "Claude (your earlier answer)"
    elif msg.out:
        who = settings.owner_name
    else:
        who = name_of(await msg.get_sender()) or "Unknown"
    ref = ref_of(msg)
    text = text_of(msg) if own else hide(text_of(msg))  # only the request itself is passed on untouched
    blocks: list[dict] = []
    if ref:
        text = f"{media.label([ref])} {text}".strip()
        blocks = await media.load(source, ref, 6)
        heard = await media.speech(source, ref)
        if heard:
            text += f" (aytilgan gap: {heard})"
        elif ref.kind in {"voice", "audio"}:
            text += " (it could not be turned into text, so say you couldn't hear it)"
    when = f", {msg.date:%d.%m %H:%M} UTC" if msg.date else ""
    return f"[{who}{when}{note}]: {text[:4000]}", blocks


# ---------------- answering ----------------
@asynccontextmanager
async def _typing(client, chat_id: int):
    """Show "typing..." while Claude works; a refused status must not cost the answer."""
    from telethon.tl.functions.messages import SetTypingRequest
    from telethon.tl.types import SendMessageTypingAction

    async def keep() -> None:
        try:
            peer = await client.get_input_entity(chat_id)
            while True:
                await client(SetTypingRequest(peer, SendMessageTypingAction()))
                await asyncio.sleep(4)
        except Exception as e:  # noqa: BLE001
            log.info("No typing status: %s", type(e).__name__)

    task = asyncio.create_task(keep())
    try:
        yield
    finally:
        task.cancel()


async def answer(client, msg, chat_title: str, is_private: bool, name_of) -> None:
    """Read around the message, ask Claude, and reply from the owner's account."""
    before, after, target = await _around(client, msg)
    guest = None if msg.out else await msg.get_sender()
    asker = settings.owner_name if guest is None else name_of(guest) or "Someone"
    known = {m.id for m in before} | {m.id for m in after}
    if target is not None and target.id not in known:
        before.insert(0, target)
    everyone = [*before, msg, *after]
    source = Files(client, everyone)

    async def part(ms: list) -> list[dict]:
        out: list[dict] = []
        for text, blocks in await asyncio.gather(*(
                _line(m, source, name_of, ", THE REQUEST REPLIES TO THIS ONE" if target is not None and m.id == target.id else "",
                      own=m is msg)
                for m in ms)):
            out += [*blocks, {"type": "text", "text": text}]
        return out

    async with _typing(client, msg.chat_id):
        old, own, new = await part(before), await part([msg]), await part(after)
        content: list[dict] = []
        if old:
            content += [{"type": "text", "text": "Messages just before (context):"}, *old]
        if new:
            content += [{"type": "text", "text": "Messages that came just after (context):"}, *new]
        asked = " ".join(TRIGGER.sub(" ", text_of(msg)).split())
        content += [{"type": "text", "text": f"\n{asker}'s message that calls you:"}, *own,
                    {"type": "text", "text": f"\nThe request: {asked}" if asked else
                     "\nThere is nothing else in it: answer the message it replies to, or else the latest ones above."}]

        visible = memory.visible(chat_id=msg.chat_id, is_private=False, speaker_id=guest.id if guest else settings.owner_id,
                                 participant_ids=set())
        if guest:
            visible = [f for f in visible if f.scope != "owner"]  # nothing about the owner for other people
        facts = memory.relevant(" ".join([asked, *(text_of(m) for m in before)]), visible)
        files = {}
        for m in everyone:
            ref = ref_of(m)
            if ref and ref.size <= media.MAX_FILE_BYTES:
                files[media.safe_name(m.id, ref)] = ref
        # Only the owner can have a voice note sent from his account: it may be his own cloned voice.
        with_media = bool(ref_of(msg)) or (target is not None and bool(ref_of(target)))
        voice = guest is None and await tts.asked_for_voice(asked, with_media)
        prompt = dict(voice_reply=voice, voice_available=guest is None and tts.enabled() and bool(tts.CURRENT["voice_id"]),
                      chat_title=chat_title, is_private=is_private, speaker=asker,
                      speaker_is_owner=guest is None, facts=facts, from_account=True,
                      has_media=any(b["type"] == "image" for b in content))
        reply = await agent.ask(f"acc:{msg.chat_id}", source, prompt, [{"role": "user", "content": content}], files)

    text = TRIGGER.sub(lambda m: m.group(0)[1:], agent.clean(reply.text)).strip()  # never call itself again
    if not text and not reply.files:
        raise RuntimeError("empty answer")
    if voice and text and await _send_voice(client, msg, text):
        text = text if md.needs_rich(text) or len(text) > settings.voice_text_too_over else ""
        if not text and not reply.files:
            return
    await send(client, msg, text, reply.files)


async def _send_voice(client, msg, text: str) -> bool:
    """The answer as a voice note with the heading Claude. False = it could not be sent, so send text."""
    from telethon.tl.types import DocumentAttributeAudio
    from telethon.utils import encode_waveform
    try:
        ogg = await tts.synthesize(text)
        seconds, wave = await tts.shape(ogg)
        f = io.BytesIO(ogg)
        f.name = "claude.ogg"
        await client.send_file(msg.chat_id, f, voice_note=True, caption=f"<b>{HEADING}</b>", parse_mode="html",
                               reply_to=msg.id, mime_type="audio/ogg", attributes=[
                                   DocumentAttributeAudio(duration=seconds, voice=True, waveform=encode_waveform(wave))])
    except Exception as e:  # noqa: BLE001 - e.g. the person doesn't accept voice messages, or ElevenLabs fails
        log.warning("Voice note from the account failed, sending text: %s: %s", type(e).__name__, str(e)[:200])
        return False
    log.info("Account voice note sent (%d s, voice %s).", seconds, tts.CURRENT["name"])
    return True


def _html(text: str, heading: bool) -> str:
    return (f"<b>{HEADING}</b>\n" if heading else "") + md.to_html(md.flat_tables(text))


async def send(client, msg, text: str, files: list[tuple[str, bytes]]) -> None:
    from telethon.errors import RPCError
    from telethon.tl.functions.messages import SendMessageRequest
    from telethon.tl.types import InputReplyToMessage, InputRichMessageMarkdown

    chat, rich = msg.chat_id, md.needs_rich(text)
    caption = ""
    if text and files and not rich and len(text) <= CAPTION_LIMIT:
        caption = _html(text, True)
    elif text:
        sent = False
        # Real tables from a personal account need Telegram Premium.
        if rich and len(text) <= md.RICH_LIMIT and getattr(await client.get_me(), "premium", False):
            try:
                await client(SendMessageRequest(
                    peer=await client.get_input_entity(chat), message="",
                    rich_message=InputRichMessageMarkdown(markdown=md.to_rich(f"**{HEADING}**\n\n{text}")),
                    reply_to=InputReplyToMessage(reply_to_msg_id=msg.id)))
                sent = True
                log.info("Account reply sent as a rich message (%d chars).", len(text))
            except RPCError as e:
                log.warning("Rich message refused for the account: %s", e)
        if not sent:
            for i, piece in enumerate(md.split(md.flat_tables(text))):
                await client.send_message(chat, _html(piece, i == 0), parse_mode="html", link_preview=False,
                                          reply_to=msg.id if i == 0 else None)
            log.info("Account reply sent (%d chars).", len(text))
    elif files:
        caption = f"<b>{HEADING}</b>"

    def named(name: str, raw: bytes) -> io.BytesIO:
        f = io.BytesIO(raw)
        f.name = name
        return f

    photos = [named(n, r) for n, r in files if deliver.is_photo(n, r)]
    others = [named(n, r) for n, r in files if not deliver.is_photo(n, r)]
    failed = None
    for batch, as_file in [(photos, False)] * bool(photos) + [([f], True) for f in others]:
        ext = batch[0].name.rsplit(".", 1)[-1].lower()
        try:
            await client.send_file(chat, batch if len(batch) > 1 else batch[0], caption=caption or None,
                                   parse_mode="html", reply_to=msg.id,
                                   force_document=as_file and ext not in {"mp4", "gif", "mp3", "m4a"})
            caption = ""
        except RPCError as e:
            log.warning("Account could not send a file: %s", e)
            failed = e
    if failed and caption:  # the text was waiting to go with a file
        await client.send_message(chat, caption, parse_mode="html", link_preview=False, reply_to=msg.id)
    if failed:
        raise failed


async def handle(client, msg, chat_title: str, is_private: bool, name_of, tell_owner) -> None:
    """Answer once; problems are told to the owner in the bot's chat, never in the other chat."""
    key = (msg.chat_id, msg.id)
    if key in _done or not await is_on():
        return
    _done[key] = None
    if not msg.out and not _within_limit(msg.sender_id):
        log.info("An allowed person reached the hourly limit.")
        return
    while len(_done) > 500:
        _done.popitem(last=False)
    async with _busy:
        try:
            await asyncio.wait_for(answer(client, msg, chat_title, is_private, name_of), 960)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("Reply from the account failed")
            await tell_owner(f"\"{chat_title or 'chat'}\" chatida akkauntingiz nomidan javob bera olmadim "
                             f"({type(e).__name__}). Xabarni qayta yozib ko'ring.")
