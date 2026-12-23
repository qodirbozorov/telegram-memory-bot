"""Calls to Claude: the chat reply and the memory-extraction step."""
from __future__ import annotations

import json
import logging

import anthropic

from .config import settings

log = logging.getLogger(__name__)

# Reads ANTHROPIC_API_KEY from the environment / .env. Swap the key any time and restart.
client = anthropic.AsyncAnthropic(max_retries=3, timeout=120.0)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_fallbacks_ok = settings.use_fallbacks


def _text(response) -> str:
    return "".join(b.text for b in response.content if getattr(b, "type", "") == "text").strip()


async def chat(system: str, messages: list[dict], max_tokens: int | None = None) -> str:
    """Return Claude's reply text. Thinking stays on (it cannot be turned off on Claude Opus 5.5);
    CHAT_EFFORT controls how much it thinks."""
    global _fallbacks_ok
    common = dict(
        model=settings.model,
        max_tokens=max_tokens or settings.chat_max_tokens,
        system=system,
        messages=messages,
        output_config={"effort": settings.chat_effort},
    )
    if _fallbacks_ok:
        try:
            # If the main model declines a request, the API re-runs it on a fallback model in the same call.
            response = await client.beta.messages.create(
                betas=[FALLBACK_BETA], fallbacks="default", **common
            )
        except anthropic.BadRequestError as e:
            log.warning("Fallbacks not accepted (%s); continuing without them.", e.message)
            _fallbacks_ok = False
            response = await client.messages.create(**common)
    else:
        response = await client.messages.create(**common)

    if response.stop_reason == "refusal":
        return "Kechirasiz, bu so'rovga javob bera olmayman."
    text = _text(response)
    if response.stop_reason == "max_tokens":
        text += "\n\n[...]"
    return text or "…"


async def json_call(system: str, prompt: str, schema: dict) -> dict | None:
    """One structured-output call that must return JSON matching `schema`."""
    try:
        response = await client.messages.create(
            model=settings.extraction_model,
            max_tokens=4000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={
                "effort": settings.memory_effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        )
    except anthropic.APIError as e:
        log.warning("Memory extraction failed: %s", e)
        return None
    if response.stop_reason != "end_turn":
        return None
    try:
        return json.loads(_text(response))
    except json.JSONDecodeError:
        log.warning("Memory extraction returned invalid JSON")
        return None
