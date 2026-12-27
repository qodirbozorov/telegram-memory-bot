"""Start the bot:  python -m bot"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from aiohttp.abc import AbstractAccessLogger

from .config import check_settings, settings
from .db import init_db
from .handlers import ME, router
from .memory import memory
from . import access, mcp_server, tts, userbot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

COMMANDS = [
    BotCommand(command="help", description="Yordam"),
    BotCommand(command="remember", description="Eslab qolish"),
    BotCommand(command="memory", description="Xotirani ko'rish"),
    BotCommand(command="forget", description="Satrni o'chirish"),
    BotCommand(command="export", description="Xotirani yuklab olish"),
    BotCommand(command="chatid", description="Chat id"),
    BotCommand(command="voice", description="Ovozli javob: on/off/auto"),
    BotCommand(command="connect", description="Telegram akkauntni ulash"),
    BotCommand(command="abduclaude", description="Akkauntdan javob: on/off"),
    BotCommand(command="sync", description="Sinxronlash holati"),
    BotCommand(command="voices", description="ElevenLabs ovozlari"),
    BotCommand(command="voice_tune", description="Ovozni sozlash"),
]


async def _prepare(bot: Bot) -> None:
    await init_db()
    await memory.load()
    await tts.choose_voice()
    await access.load()
    me = await bot.get_me()
    ME["id"], ME["username"] = me.id, me.username or ""
    await bot.set_my_commands(COMMANDS)
    try:
        await userbot.start(bot_id=me.id, bot=bot, bot_name=me.username or "")
    except Exception:  # noqa: BLE001 - the bot must run even if the userbot can't
        log.exception("Userbot did not start")
    log.info("Bot @%s ready. Memory: %d facts. Model: %s", ME["username"], memory.count(), settings.model)


class MaskedAccessLogger(AbstractAccessLogger):
    """Access log without the secret parts of the webhook and MCP addresses."""

    def log(self, request, response, time):  # noqa: A003
        path = request.path
        for prefix in ("/telegram/", "/mcp/"):
            if path.startswith(prefix):
                path = prefix + "***"
        self.logger.info("%s %s %s %.0fms", request.method, path, response.status, time * 1000)


def _webhook_path() -> str:
    # The secret is also part of the path so the URL itself is hard to guess.
    return f"/telegram/{settings.webhook_secret}"


def run_webhook() -> None:
    bot = Bot(settings.telegram_token)
    dp = Dispatcher()
    dp.include_router(router)
    url = settings.webhook_base + _webhook_path()

    async def on_startup(bot: Bot) -> None:
        await _prepare(bot)
        # Registers (or refreshes) the webhook with Telegram on every start.
        await bot.set_webhook(url, secret_token=settings.webhook_secret, drop_pending_updates=False,
                              allowed_updates=dp.resolve_used_update_types())
        log.info("Webhook set: %s/telegram/***", settings.webhook_base)

    dp.startup.register(on_startup)

    app = web.Application()

    async def health(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    # Answers Telegram right away and handles the update in the background,
    # so a slow Claude reply never makes Telegram time out and resend.
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=settings.webhook_secret,
                         handle_in_background=True).register(app, path=_webhook_path())
    mcp_server.setup(app, bot)
    setup_application(app, dp, bot=bot)
    web.run_app(app, host="0.0.0.0", port=settings.port, access_log_class=MaskedAccessLogger)


async def run_polling() -> None:
    bot = Bot(settings.telegram_token)
    dp = Dispatcher()
    dp.include_router(router)
    await _prepare(bot)
    await bot.delete_webhook(drop_pending_updates=False)  # polling and a webhook can't both be active
    log.info("Polling for updates (local mode).")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


def main() -> None:
    check_settings()
    if settings.mode == "webhook" and settings.webhook_base:
        run_webhook()
    else:
        if settings.mode == "webhook":
            log.warning("BOT_MODE=webhook but no WEBHOOK_URL / KOYEB_PUBLIC_DOMAIN: using polling instead.")
        asyncio.run(run_polling())


if __name__ == "__main__":
    main()
