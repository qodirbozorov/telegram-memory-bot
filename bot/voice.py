"""Voice messages -> text with ElevenLabs Speech-to-Text (Scribe)."""
from __future__ import annotations

import logging

import aiohttp

from .config import settings

log = logging.getLogger(__name__)
STT_URL = "https://api.elevenlabs.io/v1/speech-to-text"


class VoiceNotConfigured(RuntimeError):
    pass


async def transcribe(audio: bytes, filename: str = "voice.ogg", mime: str = "audio/ogg") -> str:
    """Send audio to ElevenLabs and return the transcript text ('' if nothing was heard)."""
    if not settings.elevenlabs_api_key:
        raise VoiceNotConfigured("ELEVENLABS_API_KEY is not set")
    form = aiohttp.FormData()
    form.add_field("model_id", settings.elevenlabs_stt_model)
    if settings.voice_language:
        form.add_field("language_code", settings.voice_language)
    form.add_field("tag_audio_events", "false")
    form.add_field("file", audio, filename=filename, content_type=mime)
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(STT_URL, data=form, headers={"xi-api-key": settings.elevenlabs_api_key}) as r:
            if r.status != 200:
                body = (await r.text())[:300]
                raise RuntimeError(f"ElevenLabs STT {r.status}: {body}")
            data = await r.json()
    return (data.get("text") or "").strip()
