"""Hide card numbers and one-time codes in messages read from the owner's Telegram account."""
from __future__ import annotations

import re

CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
CODEY = re.compile(r"(?i)\b(code|kod|код|parol|password|пароль|pin)\b[^\n]{0,20}?\b\d{4,8}\b")


def hide(text: str) -> str:
    text = CARD.sub("[raqam]", text)
    return CODEY.sub(lambda m: m.group(1) + " [yashirildi]", text)
