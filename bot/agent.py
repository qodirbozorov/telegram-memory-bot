"""One Claude reply, with its sandbox when possible. Used by the bot and by replies from the owner's account."""
from __future__ import annotations

import logging
import re

from . import brain, llm, media
from .config import settings
from .db import get_setting, set_setting

log = logging.getLogger(__name__)

MARK = re.compile(r"^\s*\[(?:\d+ ta )?(?:rasm|stiker|aylana video|video|gif|fayl|ovozli xabar|yuborildi)\b[^\]\n]*\]\s*", re.I)


def clean(answer: str) -> str:
    """Drop history marks like [yuborildi: ...] if Claude copied them into its answer."""
    while MARK.match(answer):
        answer = MARK.sub("", answer, count=1)
    return answer


async def ask(place: str, source, prompt: dict, messages: list[dict], files: dict[str, media.Ref]) -> llm.Reply:
    """place: each chat keeps its own sandbox under this name, so "make the chart blue" can continue from
    the earlier files. source: where files are downloaded from (the bot, or the owner's account)."""
    if settings.sandbox:
        async def loader(name: str) -> tuple[bytes, str]:
            ref = files[name]
            return await media.download(source, ref), ref.mime

        key = f"sandbox:{place}"[:64]
        old = await get_setting(key)
        names = list(files)
        try:
            reply = await llm.work(brain.build_system(**prompt, sandbox=True, files=names), messages,
                                   container=old, names=names, loader=loader)
        except Exception:  # noqa: BLE001 - a problem with the sandbox must not silence the bot
            log.exception("Reply with the sandbox failed, answering without it")
        else:
            if reply.container != old:
                await set_setting(key, reply.container)
            return reply
    return llm.Reply(await llm.chat(brain.build_system(**prompt), messages,
                                    # Reading out a page of text needs more room than a short reply.
                                    max_tokens=settings.max_tokens))
