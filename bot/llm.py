"""Calls to Claude: the chat reply (with its sandbox) and the memory-extraction step."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import anthropic

from .config import settings

log = logging.getLogger(__name__)

# Reads ANTHROPIC_API_KEY from the environment / .env. Swap the key any time and restart.
client = anthropic.AsyncAnthropic(max_retries=3, timeout=120.0)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_fallbacks_ok = {"plain": settings.use_fallbacks, "tools": settings.use_fallbacks}

REFUSED = "Kechirasiz, bu so'rovga javob bera olmayman."
MAX_ROUNDS = 12           # model calls in one reply
MAX_SECONDS = 900         # for one whole reply with the sandbox
MAX_FILES = 10
MAX_FILE_BYTES = 45_000_000  # Telegram lets bots send up to 50 MB

# Runs on Anthropic's servers: Python + bash in a container without internet.
CODE_TOOL = {"type": "code_execution_20250825", "name": "code_execution"}
LOAD_TOOL = {
    "name": "load_files",
    "description": "Copy files that people sent in this chat (pictures, videos, documents) into your sandbox, so "
                   "code can open or edit them. Use the exact names listed in the system prompt.",
    "input_schema": {
        "type": "object",
        "properties": {"names": {"type": "array", "items": {"type": "string"}}},
        "required": ["names"],
        "additionalProperties": False,
    },
}

Loader = Callable[[str], Awaitable[tuple[bytes, str]]]  # file name -> (content, mime type)


@dataclass
class Reply:
    text: str
    files: list[tuple[str, bytes]] = field(default_factory=list)
    container: str = ""


def _text(response) -> str:
    return "".join(b.text for b in response.content if getattr(b, "type", "") == "text").strip()


async def _create(kind: str, common: dict, timeout: float = 120.0):
    """One model call. If the main model declines, the API re-runs it on a fallback model in the same call."""
    c = client.with_options(timeout=timeout)
    if not _fallbacks_ok[kind]:
        return await c.messages.create(**common)
    try:
        return await c.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **common)
    except anthropic.BadRequestError as e:
        response = await c.messages.create(**common)  # raises again if fallbacks were not the problem
        log.warning("Fallbacks not accepted (%s); continuing without them.", e.message)
        _fallbacks_ok[kind] = False
        return response


async def chat(system: str, messages: list[dict], max_tokens: int | None = None) -> str:
    """Return Claude's reply text. Thinking stays on (it cannot be turned off on Claude Opus 5.5);
    CHAT_EFFORT controls how much it thinks."""
    response = await _create("plain", dict(
        model=settings.model,
        max_tokens=max_tokens or settings.chat_max_tokens,
        system=system,
        messages=messages,
        output_config={"effort": settings.chat_effort},
    ))
    if response.stop_reason == "refusal":
        return REFUSED
    text = _text(response)
    if response.stop_reason == "max_tokens":
        text += "\n\n[...]"
    return text or "…"


async def work(system: str, messages: list[dict], *, container: str = "", names: list[str] | None = None,
               loader: Loader | None = None) -> Reply:
    """Reply with the sandbox available: Claude may run code, load the chat's files and make new ones."""
    tools = [CODE_TOOL] + ([LOAD_TOOL] if names and loader else [])
    messages = list(messages)
    made: list[str] = []      # file ids of what Claude put in $OUTPUT_DIR
    uploaded: list[str] = []  # copies of the chat's files
    final, everything, used = "", "", False
    try:
        async with asyncio.timeout(MAX_SECONDS):
            for _ in range(MAX_ROUNDS):
                common = dict(model=settings.model, max_tokens=settings.tools_max_tokens, system=system,
                              messages=messages, tools=tools, output_config={"effort": settings.chat_effort})
                if container:
                    common["container"] = container
                try:
                    response = await _create("tools", common, timeout=600.0)
                except (anthropic.BadRequestError, anthropic.NotFoundError) as e:
                    if not container or used:
                        raise
                    log.info("Starting a new sandbox (%s).", e.message)
                    container = ""
                    common.pop("container")
                    response = await _create("tools", common, timeout=600.0)
                if getattr(response, "container", None):
                    container = response.container.id
                for b in response.content:
                    if b.type == "text":
                        final += b.text
                        everything += b.text
                    elif b.type not in {"thinking", "redacted_thinking"}:
                        final = ""  # keep only what is said after the last tool step
                        if everything and not everything.endswith("\n"):
                            everything += "\n"
                    if b.type == "server_tool_use":
                        used = True
                    if b.type == "bash_code_execution_tool_result" and b.content.type == "bash_code_execution_result":
                        made += [o.file_id for o in b.content.content]
                if response.stop_reason == "refusal":
                    return Reply(REFUSED, container=container)
                if response.stop_reason == "pause_turn":
                    messages.append({"role": "assistant", "content": response.content})
                    continue
                if response.stop_reason != "tool_use":
                    break
                used = True
                results, extra = [], []
                for b in response.content:
                    if b.type != "tool_use":
                        continue
                    done, problems = [], []
                    for name in list(dict.fromkeys((b.input or {}).get("names") or []))[:MAX_FILES]:
                        if name not in (names or []):
                            problems.append(f"{name}: no such file")
                            continue
                        try:
                            raw, mime = await loader(name)
                            f = await client.beta.files.upload(file=(name, raw, mime or "application/octet-stream"))
                        except Exception as e:  # noqa: BLE001
                            log.warning("Could not load a file into the sandbox: %s", type(e).__name__)
                            problems.append(f"{name}: could not be loaded")
                            continue
                        uploaded.append(f.id)
                        extra.append({"type": "container_upload", "file_id": f.id})
                        done.append(name)
                    say = (f"Copied into the sandbox: {', '.join(done)}. Look in $INPUT_DIR first; if a file is not "
                           "there, search for it by name with find." if done else "")
                    results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": not done,
                                    "content": " ".join(x for x in [say, "; ".join(problems)] if x) or "No names given."})
                messages += [{"role": "assistant", "content": response.content},
                             {"role": "user", "content": results + extra}]
            else:
                log.warning("Stopped after %d rounds.", MAX_ROUNDS)
        text = final.strip() or everything.strip()
        if response.stop_reason == "max_tokens":
            text += "\n\n[...]"
        files = await _fetch(made)
        if used:
            log.info("Sandbox used: %d file(s) made, %d loaded.", len(files), len(uploaded))
        return Reply(text or ("" if files else "…"), files, container)
    finally:
        await _discard(made + uploaded)


async def _fetch(file_ids: list[str]) -> list[tuple[str, bytes]]:
    """Download what Claude made. If it wrote the same name more than once, only the last one counts."""
    found: dict[str, bytes] = {}
    for fid in dict.fromkeys(file_ids):
        try:
            meta = await client.beta.files.retrieve_metadata(fid)
            if meta.size_bytes > MAX_FILE_BYTES:
                log.warning("Skipping a %d MB file.", meta.size_bytes // 1_000_000)
                continue
            data = await (await client.beta.files.download(fid)).read()
        except anthropic.APIError as e:
            log.warning("Could not download a file from the sandbox: %s", e)
            continue
        found.pop(meta.filename, None)
        found[meta.filename] = data
    return list(found.items())[-MAX_FILES:]


async def _discard(file_ids: list[str]) -> None:
    """The files are in Telegram (or no longer needed), so don't leave copies in the API's storage."""
    for fid in dict.fromkeys(file_ids):
        try:
            await client.beta.files.delete(fid)
        except Exception as e:  # noqa: BLE001
            log.info("Could not delete a stored file: %s", type(e).__name__)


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
