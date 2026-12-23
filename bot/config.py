"""Settings, read from environment variables (or a .env file next to the project)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# Other spellings people use for the same setting. The first name is the one the code reads;
# if it is empty, the first filled alias is copied into it (the Anthropic SDK reads ANTHROPIC_API_KEY itself).
ALIASES = {
    "TELEGRAM_BOT_TOKEN": ["BOT_TOKEN", "TELEGRAM_TOKEN", "TG_BOT_TOKEN", "TOKEN"],
    "ANTHROPIC_API_KEY": ["ANTROPHIC_API_KEY", "ANTROPIC_API_KEY", "ANTHROPIC_KEY", "CLAUDE_API_KEY"],
    "ELEVENLABS_API_KEY": ["ELEVEN_API_KEY", "ELEVENLABS_KEY", "ELEVEN_LABS_API_KEY", "XI_API_KEY"],
    "OWNER_ID": ["ADMIN_ID", "TELEGRAM_OWNER_ID"],
    "DATABASE_URL": ["POSTGRES_URL", "DB_URL"],
    "TG_API_ID": ["API_ID", "TELEGRAM_API_ID", "APP_ID"],
    "TG_API_HASH": ["API_HASH", "TELEGRAM_API_HASH", "APP_HASH"],
}
for _main, _alts in ALIASES.items():
    if not os.getenv(_main, "").strip():
        for _alt in _alts:
            if os.getenv(_alt, "").strip():
                os.environ[_main] = os.environ[_alt].strip()
                break


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _id_set(name: str) -> set[int]:
    raw = os.getenv(name, "")
    return {int(x) for x in raw.replace(" ", "").split(",") if x}


@dataclass(frozen=True)
class Settings:
    telegram_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    # Your own Telegram numeric id. Only you can manage memory; see README for how to find it.
    owner_id: int = field(default_factory=lambda: _int("OWNER_ID", 0))
    owner_name: str = field(default_factory=lambda: os.getenv("OWNER_NAME", "Abduqodir").strip())

    # The SDK reads ANTHROPIC_API_KEY itself. Change it in .env and restart: memory stays in the database.
    model: str = field(default_factory=lambda: os.getenv("CLAUDE_MODEL", "claude-opus-5-5").strip())
    memory_model: str = field(default_factory=lambda: os.getenv("MEMORY_MODEL", "").strip())
    chat_effort: str = field(default_factory=lambda: os.getenv("CHAT_EFFORT", "low").strip())
    memory_effort: str = field(default_factory=lambda: os.getenv("MEMORY_EFFORT", "low").strip())
    max_tokens: int = field(default_factory=lambda: _int("MAX_TOKENS", 4000))
    # Chat replies (thinking counts too, so not too low). Brevity itself comes from the prompt.
    chat_max_tokens: int = field(default_factory=lambda: _int("CHAT_MAX_TOKENS", 1500))
    # Claude's own sandbox (Anthropic's code execution): charts, pictures, files, exact calculations.
    sandbox: bool = field(default_factory=lambda: _bool("SANDBOX", True))
    # Replies with the sandbox: the code it writes counts too, so this is much higher.
    tools_max_tokens: int = field(default_factory=lambda: _int("TOOLS_MAX_TOKENS", 16000))
    # Server-side fallback if the main model declines a request (Claude API only).
    use_fallbacks: bool = field(default_factory=lambda: _bool("USE_FALLBACKS", True))

    # How Telegram reaches the bot.
    #   webhook (default): Telegram calls https://<your domain>/<path>. Needed on Koyeb, whose free
    #                      instance sleeps after an hour without traffic; an incoming update wakes it.
    #   polling: the bot asks Telegram for updates. Use this on your own PC.
    mode: str = field(default_factory=lambda: os.getenv("BOT_MODE", "webhook").strip().lower())
    # Public https base URL. On Koyeb it is filled in automatically from KOYEB_PUBLIC_DOMAIN.
    webhook_base: str = field(
        default_factory=lambda: (
            os.getenv("WEBHOOK_URL", "").strip()
            or (f"https://{os.getenv('KOYEB_PUBLIC_DOMAIN').strip()}" if os.getenv("KOYEB_PUBLIC_DOMAIN", "").strip() else "")
            or (f"https://{os.getenv('RAILWAY_PUBLIC_DOMAIN').strip()}" if os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip() else "")
        ).rstrip("/")
    )
    # Random string you choose. Telegram sends it back on every call so strangers can't post fake updates.
    webhook_secret: str = field(default_factory=lambda: os.getenv("WEBHOOK_SECRET", "").strip())
    port: int = field(default_factory=lambda: _int("PORT", 8000))

    # Empty DATABASE_URL = local SQLite file data/memory.db
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", "").strip())

    # Groups: "mention" (reply when @mentioned, replied to, or called by name),
    #         "owner" (only when YOU mention it), "all" (every message; costly).
    group_mode: str = field(default_factory=lambda: os.getenv("GROUP_MODE", "mention").strip().lower())
    bot_names: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            n.strip().lower() for n in os.getenv("BOT_NAMES", "").split(",") if n.strip()
        )
    )
    allowed_group_ids: set[int] = field(default_factory=lambda: _id_set("ALLOWED_GROUP_IDS"))
    # Private chats with people other than you (off by default so nobody else spends your credits).
    allow_others_private: bool = field(default_factory=lambda: _bool("ALLOW_OTHERS_PRIVATE", False))
    allowed_user_ids: set[int] = field(default_factory=lambda: _id_set("ALLOWED_USER_IDS"))

    # Voice messages (ElevenLabs Speech-to-Text). Empty key = voice messages get a "not set up" reply.
    elevenlabs_api_key: str = field(default_factory=lambda: os.getenv("ELEVENLABS_API_KEY", "").strip())
    elevenlabs_stt_model: str = field(default_factory=lambda: os.getenv("ELEVENLABS_STT_MODEL", "scribe_v2").strip())
    # Language code (e.g. uz, ru, en). Empty = detect automatically.
    voice_language: str = field(default_factory=lambda: os.getenv("VOICE_LANGUAGE", "").strip())
    # Longest voice message to transcribe, in seconds.
    voice_max_seconds: int = field(default_factory=lambda: _int("VOICE_MAX_SECONDS", 600))

    # Voice replies (ElevenLabs Text-to-Speech). Empty voice id = your own saved voice from your account.
    elevenlabs_voice_id: str = field(default_factory=lambda: os.getenv("ELEVENLABS_VOICE_ID", "").strip())
    elevenlabs_tts_model: str = field(default_factory=lambda: os.getenv("ELEVENLABS_TTS_MODEL", "eleven_v3").strip())
    # auto = answer in voice when you send a voice or ask for one; on = always; off = never. /voice changes it.
    voice_reply_mode: str = field(default_factory=lambda: os.getenv("VOICE_REPLY_MODE", "auto").strip().lower())
    # Replies longer than this are sent as text too (the voice note still comes).
    voice_text_too_over: int = field(default_factory=lambda: _int("VOICE_TEXT_TOO_OVER", 700))

    # Your own Telegram account (userbot) via Telethon. API id/hash from my.telegram.org.
    tg_api_id: int = field(default_factory=lambda: _int("TG_API_ID", 0))
    tg_api_hash: str = field(default_factory=lambda: os.getenv("TG_API_HASH", "").strip())
    # Encrypts the saved login session in the database. Generated by Railway; don't change it after connecting.
    session_key: str = field(default_factory=lambda: os.getenv("USERBOT_SESSION_KEY", "").strip())
    userbot_catchup_days: int = field(default_factory=lambda: _int("USERBOT_CATCHUP_DAYS", 3))
    # How often new chats are turned into memory lines (hours).
    userbot_facts_every_hours: int = field(default_factory=lambda: _int("USERBOT_FACTS_EVERY_HOURS", 6))

    # Words that make Claude answer from the owner's own account when HE writes them as @word or #word.
    account_triggers: tuple[str, ...] = field(default_factory=lambda: tuple(
        w.strip().lstrip("@#").lower() for w in os.getenv("ACCOUNT_TRIGGERS", "abduclaude").split(",") if w.strip(" @#")))
    # How many messages before (and after) that one Claude reads.
    account_context: int = field(default_factory=lambda: _int("ACCOUNT_CONTEXT", 3))

    # Answers an hour from the owner's account for each other person he allowed.
    account_guest_limit: int = field(default_factory=lambda: _int("ACCOUNT_GUEST_LIMIT", 10))

    # Remote MCP connector (/mcp). 24+ random characters; empty = off.
    mcp_auth_token: str = field(default_factory=lambda: os.getenv("MCP_AUTH_TOKEN", "").strip())

    # Memory behaviour
    auto_learn: bool = field(default_factory=lambda: _bool("AUTO_LEARN", True))
    learn_from: str = field(default_factory=lambda: os.getenv("LEARN_FROM", "owner").strip().lower())
    owner_memory_in_groups: bool = field(default_factory=lambda: _bool("OWNER_MEMORY_IN_GROUPS", True))
    facts_per_prompt: int = field(default_factory=lambda: _int("FACTS_PER_PROMPT", 30))
    history_messages: int = field(default_factory=lambda: _int("HISTORY_MESSAGES", 20))
    language_hint: str = field(
        default_factory=lambda: os.getenv(
            "LANGUAGE_HINT", "Reply in the language the person writes in (usually Uzbek)."
        ).strip()
    )

    @property
    def extraction_model(self) -> str:
        return self.memory_model or self.model


settings = Settings()


def check_settings() -> None:
    missing = []
    if not settings.telegram_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)}. Copy .env.example to .env and fill it in.")
    if not settings.owner_id:
        import logging
        logging.getLogger("bot").warning(
            "OWNER_ID is not set: the bot will only answer /chatid. Send it /chatid, put your id in OWNER_ID, restart."
        )
    if os.getenv("KOYEB_PUBLIC_DOMAIN") and not settings.database_url:
        import logging
        logging.getLogger("bot").warning(
            "No DATABASE_URL on Koyeb: memory goes to a local file that is wiped on every restart. Set DATABASE_URL."
        )
    if settings.mode not in {"webhook", "polling"}:
        raise SystemExit("BOT_MODE must be webhook or polling")
    if settings.mode == "webhook" and settings.webhook_base and not settings.webhook_secret:
        raise SystemExit("Set WEBHOOK_SECRET (any long random string, letters/digits/_/- only).")
    if settings.group_mode not in {"mention", "owner", "all"}:
        raise SystemExit("GROUP_MODE must be mention, owner or all")
