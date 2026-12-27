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
MAX_CHARS = 4500  # about 5 minutes of speech

# (stability, similarity) for Eleven v4, which has only these two controls. The first one is what the ElevenLabs
# site starts with; /voice_tune sends one sample of each and saves the one that is picked.
TUNES = {"a": (0.5, 0.75), "b": (0.5, 0.95), "c": (0.3, 0.85)}
# Text with [tags] is acted, and a high stability holds the voice back, so it gets at most this much.
ACTED_STABILITY = 0.3

# The voice in use: {"voice_id": ..., "name": ...}. Filled by choose_voice() at start-up.
CURRENT: dict[str, str] = {"voice_id": "", "name": ""}

ASK_VOICE = re.compile(
    r"\btts\b|ovozli|ovoz bilan|ovozda|ovozga|ovozingda|o'qib ber|aytib ber|audio|голосов|голосом|озвуч|"
    r"voice|out loud|read (it|this) aloud|say it",
    re.IGNORECASE,
)


# Next to a picture or a file, "o'qib ber" means "read what it says", so only a clear request for sound counts.
ASK_VOICE_WITH_MEDIA = re.compile(r"\btts\b|ovozli|ovoz bilan|ovozda|ovozingda|голосом|out loud|aloud", re.IGNORECASE)


# A clear request to send a voice note, used in the owner's own chats, where a wrong guess would send his voice to
# someone. "narxini aytib ber" (tell) or "ovozli xabarni tushuntir" (explain that voice message) are not one.
_SEND = r"(?:yubor|jo'nat|jonat|tashla|javob|ayt|o'qi|oqi|gapir|qil|yoz|ber|юбор|жўнат|ташла|жавоб|айт|ўқи|гапир|қил|ёз|бер)"
VOICE_NOTE = re.compile(
    r"\btts\b|\bovoz(?:im|ing)?da\b|\bovoz(?:im|ing)? bilan\b|\b(?:ovoz|овоз)(?:imni|ingni)?\s+" + _SEND
    + r"|\b(?:ovozli|овозли)(?:\s+(?:xabar|habar|хабар))?(?:\s+(?:bilan|qilib|tarzda|билан|қилиб))?\s*(?:$|[.,!?:\n])"
    + r"|\b(?:ovozli|овозли)(?!\s+(?:xabar|habar|хабар)\w*(?:ga|ni|da|dagi|ning|dan|га|ни|да|даги|нинг|дан)\b)(?:\s+[\w']+){0,3}?\s+" + _SEND
    + r"|\b(?:ovozli|овозли)\s+(?:xabar|habar|хабар)\s+(?:bilan|qilib|билан|қилиб)"
    + r"|\b(?:ovozli|овозли)\s+(?:xabar|habar|хабар)(?:da|ni|да|ни)\s+(?:javob|yubor|jo'nat|jonat|tashla|жавоб|юбор|жўнат|ташла)"
    + r"|\baudio(?:\s+(?:xabar|habar|qilib|tarzida|javob))?\s+(?:yubor|jo'nat|jonat|tashla|javob|qil|yoz|ber)|\bgapirib\s+(?:yubor|jo'nat|tashla)"
    + r"|голосом|(?:отправь|запиши|скинь|пришли|ответь)\s+(?:\w+\s+){0,2}голосов|озвуч"
    + r"|(?:send|record|reply|answer)\b.{0,30}\bvoice\b|\b(?:by|with|as|in) (?:a )?voice\b|out loud",
    re.IGNORECASE)
# "turn it into text"
TO_TEXT = re.compile(r"matnga|матнга|matn qil|transkri|transcri|расшифр|в текст", re.IGNORECASE)


def asks_for_note(text: str) -> bool:
    text = re.sub(r"[`´‘’ʻʼ]", "'", text)
    return bool(VOICE_NOTE.search(text)) and not TO_TEXT.search(text)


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
    want = m != "off" and (m == "on" or from_voice or bool(ask.search(text.replace("’", "'"))) or asks_for_note(text))
    log.info("Voice reply: %s (mode %s, from voice %s)", "yes" if want else "no", m, from_voice)
    return want


async def asked_for_voice(text: str) -> bool:
    """For answers from the owner's account: a voice note only when the request asks for one (not in /voice on)."""
    if not enabled() or not CURRENT["voice_id"] or await mode() == "off":
        return False
    return asks_for_note(text)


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


# [sighs], [crying]: Eleven v3 and v4 act these instead of reading them. They are free-form, but in English, so the
# usual Uzbek ones are translated in case Claude (or whoever typed the text) left them in Uzbek.
TAG = re.compile(r"\[([^\[\]\n]{1,80})\](?!\()")  # not a [link](...)
UZBEK_TAGS = [(re.compile(uz), en) for uz, en in (
    (r"xo'rsin|xursin|uh tort", "sighs"), (r"yig'la|yig'i|yigla", "crying"), (r"jilmay|tabassum", "smiling, warm"),
    (r"\bkul", "laughs"), (r"pichir|shivir", "whispers"), (r"baqir|qichqir", "shouting"),
    (r"\bmast", "drunk, slurred speech"), (r"xafa|g'amgin|ma'yus", "sad"), (r"jahl|g'azab|asabiy|achchiq", "angry"),
    (r"hayajon", "excited"), (r"xursand|quvnoq|shodon", "happy"), (r"charcha|horg'in", "tired"), (r"qo'rq", "scared"),
    (r"hayron|hayrat|ajablan", "surprised"), (r"kinoya|piching", "sarcastic"), (r"sokin|xotirjam", "calm"),
    (r"jiddiy", "serious"), (r"mehr|iliq", "warm, gentle"), (r"pauza|\bjim", "short pause"), (r"nafas", "inhales deeply"),
    (r"o'yla", "thoughtful"), (r"uyal", "shy"), (r"yo'tal", "coughs"), (r"uyqu", "sleepy"))]

EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u20E3]+")


def can_act() -> bool:
    return settings.elevenlabs_tts_model.startswith(("eleven_v3", "eleven_v4"))


def _tag(m: re.Match) -> str:
    inner = " ".join(m.group(1).lower().split())
    for uz, en in UZBEK_TAGS:
        if uz.search(inner):
            return f"[{en}]"
    # A footnote like [1], or a tag the voice would not understand, is left out rather than read aloud.
    return f"[{inner}]" if re.fullmatch(r"[a-z][a-z ,-]*", inner) else ""


def without_tags(text: str) -> str:
    """The same answer for reading: sent as text, or kept in the history."""
    plain = re.sub(r"[ \t]+([.,!?…])", r"\1", re.sub(r"[ \t]{2,}", " ", TAG.sub("", text)))
    return "\n".join(line.strip() for line in plain.splitlines()).strip() or text


def _clean_for_speech(text: str) -> str:
    """The text as it should be read. The voice takes its pauses and tone from punctuation and paragraphs, so
    those stay (and are added where a line has none); Markdown, links and emoji go."""
    text = re.sub(r"(?<=\w)[`´‘’ʻʼ](?=\w)", "'", text)  # o`zbek, oʻzbek, o‘zbek -> o'zbek
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = TAG.sub(_tag, text) if can_act() else TAG.sub("", text)
    text = re.sub(r"https?://\S+", "", text)
    text = EMOJI.sub("", text)
    text = re.sub(r"(?<=\w)_(?=\w)", " ", text)  # voice_tune -> voice tune
    paragraphs = []
    for block in re.split(r"\n\s*\n", text):
        lines = []
        for line in block.splitlines():
            line = re.sub(r"^\s*(?:[-•*]|#+|>)\s+", "", line)
            line = " ".join(re.sub(r"[*_`#>|]+", "", line).split())
            if not re.search(r"\w", line):
                continue
            lines.append(line if re.search(r"[.!?…,:;—–-][\"'»”)]*$|\]$", line) else line + ".")
        if lines:
            paragraph = " ".join(lines)
            paragraphs.append(re.sub(r"^((?:\[[^\]]*\]\s*)*)(\w)", lambda m: m.group(1) + m.group(2).upper(), paragraph))
    return "\n\n".join(paragraphs)[:MAX_CHARS]


ENGLISH = {"the", "and", "are", "you", "of", "to", "this", "that", "for", "with", "hello", "hi", "what", "have", "was",
           "not", "your", "my", "we", "how"}
UZBEK = {"va", "bu", "men", "siz", "sen", "biz", "ha", "yo'q", "uchun", "bilan", "bor", "salom", "nima", "qanday",
         "kerak", "edi", "ham", "emas", "deb", "shu"}


def _language(text: str) -> str:
    """uz, ru or en. Without it the model guesses, and short Uzbek texts come out with a foreign accent."""
    low = TAG.sub(" ", text).lower()
    cyrillic = len(re.findall(r"[а-яёўқғҳ]", low))
    if cyrillic > len(re.findall(r"[a-z]", low)):
        return "uz" if re.search(r"[ўқғҳ]", low) else "ru"
    words = re.findall(r"[a-z']+", low)
    return "en" if sum(w in ENGLISH for w in words) > sum(w in UZBEK or "o'" in w or "g'" in w for w in words) else "uz"


async def tune() -> tuple[float, float]:
    return TUNES.get(await get_setting("voice_tune"), TUNES["a"])


async def synthesize(text: str, tuned: tuple[float, float] | None = None) -> bytes:
    """Text -> OGG/Opus bytes ready for Telegram's send_voice."""
    if not CURRENT["voice_id"]:
        raise RuntimeError("no voice chosen")
    text = _clean_for_speech(text)
    if not text:
        raise RuntimeError("nothing to say")
    tags = TAG.findall(text)
    model = settings.elevenlabs_tts_model
    body: dict = {"text": text, "model_id": model}
    if model.startswith("eleven_v4"):
        stability, similarity = tuned or await tune()
        if tags and not tuned:
            stability = min(stability, ACTED_STABILITY)
        body["language_code"] = _language(text)
        body["voice_settings"] = {"stability": stability, "similarity_boost": similarity}
    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(f"{API}/text-to-speech/{CURRENT['voice_id']}",
                          params={"output_format": "mp3_44100_128"}, json=body, headers=_headers()) as r:
            if r.status != 200:
                raise RuntimeError(f"ElevenLabs TTS {r.status}: {(await r.text())[:300]}")
            mp3 = await r.read()
    log.info("Speech made: model %s, language %s, settings %s, tags %s, %d characters.", model, body.get("language_code", "auto"),
             body.get("voice_settings", "saved"), tags or "none", len(text))
    return await _to_ogg_opus(mp3)


async def _to_ogg_opus(mp3: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
        "-c:a", "libopus", "-b:a", "96k", "-ac", "1", "-ar", "48000", "-f", "ogg", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(mp3)
    if proc.returncode != 0 or not out:
        raise RuntimeError(f"ffmpeg failed: {err.decode(errors='replace')[:300]}")
    return out
