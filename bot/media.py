"""Everything people send besides text -> something Claude can look at.

photo, picture file     -> the picture
sticker                 -> the picture; animated (.tgs) and video (.webm) stickers as a few frames
round video, video, GIF -> frames spread over the whole length; speech is transcribed (ElevenLabs)
voice, audio            -> transcribed (when someone replies to one)
any other file          -> not shown directly; Claude loads it into its sandbox when it needs it

Only Telegram's file ids are stored (table message_media). Files are downloaded again when needed,
so follow-up questions still work after a restart.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
import re
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot
from aiogram.types import Message
from PIL import Image, ImageOps
from sqlalchemy import select

from . import voice
from .config import settings
from .db import MessageMedia, Session

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 20_000_000   # Telegram's own download limit for bots
MAX_SIDE = 2000               # longest side of a picture in pixels; larger ones are scaled down
FRAME_SIDE = 768              # longest side of a video frame
MAX_SEND_BYTES = 3_000_000    # above this a picture is re-saved as JPEG
MAX_PER_MESSAGE = 10          # a Telegram album has at most 10
MAX_FRAMES = 12               # frames taken from one video
HISTORY_WINDOW = 10           # follow-up questions see media within this many latest messages
HISTORY_BUDGET = 3            # ...up to this many pictures, or one video
_CACHE_SIZE = 16
_API_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}

VISUAL = {"photo", "sticker", "sticker_video", "sticker_tgs", "round", "video", "gif"}
MOVING = {"sticker_video", "sticker_tgs", "round", "video", "gif"}
SPOKEN = {"round", "video", "voice", "audio"}
NAMES = {"photo": "rasm", "sticker": "stiker", "sticker_video": "stiker", "sticker_tgs": "stiker",
         "round": "aylana video", "video": "video", "gif": "gif", "voice": "ovozli xabar",
         "audio": "audio", "file": "fayl"}
_EXT = {"photo": "jpg", "sticker": "webp", "sticker_video": "webm", "sticker_tgs": "tgs", "round": "mp4",
        "video": "mp4", "gif": "mp4", "voice": "ogg", "audio": "mp3", "file": "bin"}

_cache: OrderedDict[tuple[str, int], list[dict]] = OrderedDict()


@dataclass(frozen=True)
class Ref:
    kind: str
    file_id: str
    unique_id: str  # the same file has the same unique_id in every message
    size: int = 0
    duration: int = 0
    name: str = ""   # file name, or the emoji of a sticker
    mime: str = ""


# ---------------- what is in a message ----------------
def ref_of(m: Message | None) -> Ref | None:
    if m is None:
        return None

    def make(kind: str, f, duration: int = 0, name: str = "") -> Ref:
        return Ref(kind, f.file_id, f.file_unique_id, f.file_size or 0, duration or 0, name or "",
                   getattr(f, "mime_type", None) or "")

    if m.photo:
        return make("photo", m.photo[-1])  # Telegram lists the sizes from small to large
    if m.sticker:
        kind = "sticker_tgs" if m.sticker.is_animated else "sticker_video" if m.sticker.is_video else "sticker"
        return make(kind, m.sticker, name=m.sticker.emoji or "")
    if m.video_note:
        return make("round", m.video_note, m.video_note.duration)
    if m.video:
        return make("video", m.video, m.video.duration, m.video.file_name or "")
    if m.animation:  # Telegram fills `document` too for GIFs, so this comes first
        return make("gif", m.animation, m.animation.duration, m.animation.file_name or "")
    if m.voice:
        return make("voice", m.voice, m.voice.duration)
    if m.audio:
        return make("audio", m.audio, m.audio.duration, m.audio.file_name or m.audio.title or "")
    if m.document:
        mime = m.document.mime_type or ""
        kind = "photo" if mime.startswith("image/") else "video" if mime.startswith("video/") else "file"
        return make(kind, m.document, name=m.document.file_name or "")
    return None


def is_media(m: Message) -> bool:
    """Media meant as a normal message (a caption starting with / is a command). Voice has its own handler."""
    ref = ref_of(m)
    return ref is not None and ref.kind not in {"voice", "audio"} and not (m.caption or "").lstrip().startswith("/")


def label(refs: list[Ref]) -> str:
    """Short mark for the chat history, e.g. '[rasm]', '[stiker 😀]', '[video, 12 s]', '[3 ta rasm]'."""
    if not refs:
        return ""
    if len(refs) > 1 and len({r.kind for r in refs}) == 1 and refs[0].kind != "file":
        return f"[{len(refs)} ta {NAMES[refs[0].kind]}]"
    parts = []
    for r in refs:
        s = NAMES[r.kind]
        if r.kind.startswith("sticker") and r.name:
            s += f" {r.name}"
        elif r.kind == "file":
            s += f": {r.name or 'nomsiz'}"
        elif r.duration and r.kind != "gif":
            s += f", {r.duration} s"
        parts.append(s)
    return f"[{'; '.join(parts)}]"


def describe_other(m: Message) -> str:
    """Location, contact, poll... as one line of text ('' when there is nothing to describe)."""
    if m.venue:
        v = m.venue
        return f"[joy: {v.title}, {v.address} ({v.location.latitude}, {v.location.longitude})]"
    if m.location:
        return f"[lokatsiya: {m.location.latitude}, {m.location.longitude}]"
    if m.contact:
        c = m.contact
        return f"[kontakt: {' '.join(x for x in (c.first_name, c.last_name) if x)}, {c.phone_number}]"
    if m.poll:
        return f"[so'rovnoma: {m.poll.question} | " + " | ".join(o.text for o in m.poll.options) + "]"
    if m.dice:
        return f"[{m.dice.emoji} tushdi: {m.dice.value}]"
    return ""


# ---------------- pictures ----------------
def _to_block(raw: bytes, max_side: int = MAX_SIDE, quality: int = 90) -> dict:
    """Check the file really is a picture, turn it upright, shrink it if needed, and encode it."""
    with Image.open(io.BytesIO(raw)) as im:
        media_type = _API_TYPES.get(im.format or "")
        rotated = im.getexif().get(0x0112, 1) != 1
        see_through = im.mode in {"RGBA", "LA", "PA"} or "transparency" in im.info
        if (not media_type or rotated or see_through or getattr(im, "n_frames", 1) > 1
                or max(im.size) > max_side or len(raw) > MAX_SEND_BYTES):
            im.draft("RGB", (max_side, max_side))  # cheaper decoding of very large JPEGs
            pic = ImageOps.exif_transpose(im)
            pic.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            raw, media_type = _jpeg(pic, quality), "image/jpeg"
        else:
            im.load()  # raises if the file is damaged
    return _block(raw, media_type)


def _jpeg(pic: Image.Image, quality: int = 90) -> bytes:
    if pic.mode in {"RGBA", "LA", "P", "PA"}:  # see-through parts (stickers) go on white
        pic = pic.convert("RGBA")
        white = Image.new("RGB", pic.size, "white")
        white.paste(pic, mask=pic.getchannel("A"))
        pic = white
    buf = io.BytesIO()
    pic.convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _block(raw: bytes, media_type: str) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                        "data": base64.standard_b64encode(raw).decode()}}


# ---------------- moving pictures ----------------
async def _run(*args: str, timeout: float = 120) -> tuple[int, bytes, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out, err.decode(errors="replace")[-300:]


async def _length(path: Path) -> float:
    _, out, _ = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path))
    try:
        return max(float(out.decode().strip()), 0.0)
    except ValueError:
        return 0.0


def _frame_count(seconds: float, most: int) -> int:
    """3 frames for a short clip, about one every 2 seconds, never more than `most`."""
    return max(1, min(most, max(3, math.ceil(seconds / 2))))


async def _video_frames(raw: bytes, kind: str, most: int) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp, "in")
        src.write_bytes(raw)
        seconds = await _length(src) or 1.0
        n = _frame_count(seconds, most)
        # The libvpx decoder keeps the transparency of video stickers; long videos are read by key frames only.
        first = ["-c:v", "libvpx-vp9"] if kind == "sticker_video" else ["-skip_frame", "nokey"] if seconds > 120 else []
        code, _, err = await _run(
            "ffmpeg", "-v", "error", *first, "-i", str(src), "-an",
            "-vf", f"fps={n / seconds:.6f},scale=w={FRAME_SIDE}:h={FRAME_SIDE}:force_original_aspect_ratio=decrease",
            "-frames:v", str(n), str(Path(tmp, "f%03d.png")))
        files = sorted(Path(tmp).glob("f*.png"))
        if not files:
            raise RuntimeError(f"ffmpeg gave no frames ({code}): {err}")
        return await asyncio.to_thread(
            lambda: _label_frames([(i * seconds / n, _to_jpeg_block(f.read_bytes())) for i, f in enumerate(files)]))


def _to_jpeg_block(png: bytes) -> dict:
    with Image.open(io.BytesIO(png)) as im:
        return _block(_jpeg(im, 82), "image/jpeg")


def _label_frames(frames: list[tuple[float, dict]]) -> list[dict]:
    out: list[dict] = []
    for i, (t, block) in enumerate(frames, 1):
        out += [{"type": "text", "text": f"(kadr {i}/{len(frames)}, {t:.1f} s)"}, block]
    return out


def _tgs_frames(raw: bytes, most: int) -> list[dict]:
    from rlottie_python import LottieAnimation
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp, "s.tgs")
        src.write_bytes(raw)
        with LottieAnimation.from_tgs(str(src)) as anim:
            total, fps = anim.lottie_animation_get_totalframe(), anim.lottie_animation_get_framerate() or 60
            n = min(4, most)
            return _label_frames([
                (f / fps, _block(_jpeg(anim.render_pillow_frame(frame_num=f)), "image/jpeg"))
                for f in dict.fromkeys(int(total * i / n) for i in range(n))])


# ---------------- loading ----------------
async def download(bot: Bot, ref: Ref) -> bytes:
    if ref.size > MAX_FILE_BYTES:
        raise ValueError("file is over 20 MB")
    buf = await bot.download(ref.file_id)
    return buf.read()


async def load(bot: Bot, ref: Ref, most_frames: int = MAX_FRAMES) -> list[dict]:
    """Image blocks for one photo, sticker or video; [] if it can't be shown."""
    if ref.kind not in VISUAL:
        return []
    key = (ref.unique_id, most_frames if ref.kind in MOVING else 0)
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    try:
        raw = await download(bot, ref)
        if ref.kind == "sticker_tgs":
            blocks = await asyncio.to_thread(_tgs_frames, raw, most_frames)
        elif ref.kind in MOVING:
            blocks = await _video_frames(raw, ref.kind, min(4, most_frames) if ref.kind == "sticker_video" else most_frames)
        else:
            blocks = [await asyncio.to_thread(_to_block, raw)]
    except Exception as e:  # noqa: BLE001 - an unreadable file must not stop the reply
        log.warning("Could not read a %s: %s: %s", ref.kind, type(e).__name__, str(e)[:200])
        return []
    _cache[key] = blocks
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return blocks


async def speech(bot: Bot, ref: Ref) -> str:
    """What is said in a round video, video, voice or audio ('' if nothing, or if it can't be transcribed)."""
    if ref.kind not in SPOKEN or not settings.elevenlabs_api_key:
        return ""
    try:
        raw = await download(bot, ref)
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp, "in"), Path(tmp, "out.ogg")
            src.write_bytes(raw)
            code, _, _ = await _run("ffmpeg", "-v", "error", "-i", str(src), "-vn", "-t", str(settings.voice_max_seconds),
                                    "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "32k", str(dst))
            if code != 0 or not dst.exists() or dst.stat().st_size < 500:
                log.info("Nothing to hear in a %s (no sound track).", ref.kind)
                return ""
            audio = dst.read_bytes()
        text = await voice.transcribe(audio)
        log.info("Heard %d characters in a %s of %d s.", len(text), ref.kind, ref.duration)
        return text
    except Exception as e:  # noqa: BLE001
        log.warning("Could not transcribe a %s: %s: %s", ref.kind, type(e).__name__, str(e)[:200])
        return ""


async def save_refs(message_id: int, chat_id: int, refs: list[Ref]) -> None:
    if not refs:
        return
    async with Session() as s:
        s.add_all([MessageMedia(message_id=message_id, chat_id=chat_id, kind=r.kind, file_id=r.file_id,
                                unique_id=r.unique_id, size=r.size, duration=r.duration, name=r.name[:256],
                                mime=r.mime[:128]) for r in refs])
        await s.commit()


def _row_ref(r: MessageMedia) -> Ref:
    return Ref(r.kind, r.file_id, r.unique_id, r.size, r.duration, r.name, r.mime)


@dataclass
class Seen:
    """What Claude gets for one reply."""
    blocks: dict[int, list[dict]]  # image blocks per stored message id
    files: dict[str, Ref]          # name -> file it may load into its sandbox


async def for_reply(bot: Bot, history_ids: list[int], current_id: int) -> Seen:
    """Everything in the current message, plus a little of the latest earlier media for follow-up questions."""
    ids = list(dict.fromkeys([*history_ids[-HISTORY_WINDOW:], current_id]))
    async with Session() as s:
        rows = list((await s.execute(
            select(MessageMedia).where(MessageMedia.message_id.in_(ids)).order_by(MessageMedia.id)
        )).scalars().all())
    chosen = [r for r in rows if r.message_id == current_id and r.kind in VISUAL][:MAX_PER_MESSAGE]
    seen = {r.unique_id for r in chosen}
    moving = sum(r.kind in MOVING for r in chosen)
    frames = MAX_FRAMES if moving <= 1 else max(3, 24 // moving)
    budget = HISTORY_BUDGET
    for r in reversed(rows):
        cost = HISTORY_BUDGET if r.kind in {"round", "video", "gif"} else 1
        if r.message_id == current_id or r.kind not in VISUAL or r.unique_id in seen or cost > budget:
            continue
        seen.add(r.unique_id)
        chosen.append(r)
        budget -= cost
    chosen.sort(key=lambda r: r.id)
    loaded = await asyncio.gather(*(load(bot, _row_ref(r), frames) for r in chosen))
    blocks: dict[int, list[dict]] = {}
    for r, b in zip(chosen, loaded):
        if b:
            blocks.setdefault(r.message_id, []).extend(b)
    files: dict[str, Ref] = {}
    for r in rows[-20:]:
        if r.size <= MAX_FILE_BYTES:
            files[safe_name(r.id, _row_ref(r))] = _row_ref(r)
    return Seen(blocks, files)


def safe_name(number: int, ref: Ref) -> str:
    """A safe, unique name for the sandbox."""
    base = re.sub(r"[^\w.\-]+", "_", Path(ref.name).name).strip("._") if "sticker" not in ref.kind else ""
    if "." not in base:
        ext = "png" if ref.mime == "image/png" else _EXT[ref.kind]
        base = f"{base or NAMES[ref.kind].replace(' ', '_')}.{ext}"
    return f"{number}_{base[-80:]}"
