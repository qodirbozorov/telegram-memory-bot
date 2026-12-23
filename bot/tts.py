"""Voice replies: ElevenLabs Text-to-Speech -> Telegram voice note (OGG/Opus via ffmpeg)."""
from __future__ import annotations

import asyncio
import logging
import re
from array import array

import aiohttp

from .config import settings
from .db import get_setting, set_setting

log = logging.getLogger(__name__)
API = "https://api.elevenlabs.io/v1"
OWN_CATEGORIES = {"cloned", "generated", "professional"}
MAX_CHARS = 4500  # eleven_v3 takes up to 5000 characters per request

# The voice in use: {"voice_id": ..., "name": ...}. Filled by choose_voice() at start-up.
CURRENT: dict[str, str] = {"voice_id": "", "name": ""}

ASK_VOICE = re.compile(
    r"\btts\b|ovozli|ovoz bilan|ovozda|ovozga|ovozingda|o'qib ber|aytib ber|audio|голосов|голосом|озвуч|"
    r"voice|out loud|read (it|this) aloud|say it",
    re.IGNORECASE,
)


# Next to a picture or a file, "o'qib ber" means "read what it says", so only a clear request for sound counts.
ASK_VOICE_WITH_MEDIA = re.compile(r"\btts\b|ovozli|ovoz bilan|ovozda|ovozingda|голосом|out loud|aloud", re.IGNORECASE)


# "ovoz yubor", "ovoz qilib", "nimaga ovoz yo'q"... in a request to the owner's account.
VOICE_NOTE = re.compile(r"\bovoz(?:ini|ini\w+|ingiz\w*|ing\w*)?\s+(?:yubor|jo'nat|qil|tashla|yoz)|голосов\w*|voice (?:note|message)", re.IGNORECASE)


def enabled() -> bool:
    return bool(settings.elevenlabs_api_key)


def _headers() -> dict:
    return {"xi-api-key": settings.elevenlabs_api_key}


async def list_voices() -> list[dict]:
    """Voices in the account: [{voice_id, name, category}], your own ones first."""
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(f"{API}/voices", headers=_headers()) as r:
            if r.status != 200:
                raise RuntimeError(f"ElevenLabs voices {r.status}: {(await r.text())[:200]}")
            data = await r.json()
    voices = []
    for v in data.get("voices", []):
        labels = v.get("labels") or {}
        info = ", ".join(x for x in (labels.get("gender"), labels.get("age"), labels.get("accent"),
                                     labels.get("description") or labels.get("descriptive")) if x)
        voices.append({"voice_id": v.get("voice_id", ""), "name": v.get("name", ""),
                       "category": v.get("category", ""), "info": info})
    voices.sort(key=lambda v: v["category"] not in OWN_CATEGORIES)
    return voices


async def choose_voice() -> None:
    """ELEVENLABS_VOICE_ID wins; then the voice picked with /voice_set; then your own saved voice."""
    if not enabled():
        return
    try:
        voices = await list_voices()
    except Exception as e:  # noqa: BLE001
        log.warning("Could not list ElevenLabs voices: %s", e)
        voices = []
    by_id = {v["voice_id"]: v for v in voices}
    wanted = settings.elevenlabs_voice_id or await get_setting("voice_id")
    if wanted:
        CURRENT.update(voice_id=wanted, name=by_id.get(wanted, {}).get("name", wanted))
    else:
        own = [v for v in voices if v["category"] in OWN_CATEGORIES]
        pick = (own or voices or [None])[0]
        if pick:
            CURRENT.update(voice_id=pick["voice_id"], name=pick["name"])
    if CURRENT["voice_id"]:
        log.info("Voice replies use the ElevenLabs voice: %s", CURRENT["name"])
    else:
        log.warning("No ElevenLabs voice found: voice replies are off until one is chosen with /voice_set.")


async def set_voice(name_or_id: str) -> dict | None:
    """Pick a voice by name (case-insensitive, start of name is enough) or by id; saved in the database."""
    voices = await list_voices()
    q = name_or_id.strip().lower()
    match = next((v for v in voices if v["voice_id"] == name_or_id.strip()), None) \
        or next((v for v in voices if v["name"].lower() == q), None) \
        or next((v for v in voices if v["name"].lower().startswith(q)), None)
    if not match:
        return None
    await set_setting("voice_id", match["voice_id"])
    CURRENT.update(voice_id=match["voice_id"], name=match["name"])
    return match


async def mode() -> str:
    m = (await get_setting("voice_mode")) or settings.voice_reply_mode
    return m if m in {"auto", "on", "off"} else "auto"


async def want_voice(text: str, from_voice: bool, with_media: bool = False) -> bool:
    if not enabled() or not CURRENT["voice_id"]:
        return False
    m = await mode()
    ask = ASK_VOICE_WITH_MEDIA if with_media else ASK_VOICE
    want = m != "off" and (m == "on" or from_voice or bool(ask.search(text.replace("’", "'"))))
    log.info("Voice reply: %s (mode %s, from voice %s)", "yes" if want else "no", m, from_voice)
    return want


async def asked_for_voice(text: str, with_media: bool) -> bool:
    """For answers from the owner's account: a voice note only when the request asks for one (not in /voice on)."""
    if not enabled() or not CURRENT["voice_id"] or await mode() == "off":
        return False
    ask = ASK_VOICE_WITH_MEDIA if with_media else ASK_VOICE
    return bool(ask.search(text.replace("’", "'")) or VOICE_NOTE.search(text.replace("’", "'")))


async def shape(ogg: bytes) -> tuple[int, bytes]:
    """(seconds, 100 loudness values 0-31) of a voice note, which Telegram shows as its length and wave."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    pcm, _ = await proc.communicate(ogg)
    samples = array("h", pcm[: len(pcm) // 2 * 2])
    if not samples:
        return 1, bytes(100)
    step = max(1, len(samples) // 100)
    loud = [max(map(abs, samples[i * step:(i + 1) * step] or [0])) for i in range(100)]
    top = max(loud) or 1
    return max(1, round(len(samples) / 8000)), bytes(round(31 * x / top) for x in loud)


def _clean_for_speech(text: str) -> str:
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_`#>|]+", "", text)
    return " ".join(text.split())[:MAX_CHARS]


async def synthesize(text: str) -> bytes:
    """Text -> OGG/Opus bytes ready for Telegram's send_voice."""
    if not CURRENT["voice_id"]:
        raise RuntimeError("no voice chosen")
    body = {"text": _clean_for_speech(text), "model_id": settings.elevenlabs_tts_model}
    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(f"{API}/text-to-speech/{CURRENT['voice_id']}",
                          params={"output_format": "mp3_44100_128"}, json=body, headers=_headers()) as r:
            if r.status != 200:
                raise RuntimeError(f"ElevenLabs TTS {r.status}: {(await r.text())[:300]}")
            mp3 = await r.read()
    return await _to_ogg_opus(mp3)


async def _to_ogg_opus(mp3: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
        "-c:a", "libopus", "-b:a", "48k", "-ac", "1", "-ar", "48000", "-f", "ogg", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(mp3)
    if proc.returncode != 0 or not out:
        raise RuntimeError(f"ffmpeg failed: {err.decode(errors='replace')[:300]}")
    return out
