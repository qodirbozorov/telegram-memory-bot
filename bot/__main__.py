"""Start the bot:  python -m bot"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from .config import check_settings, settings
from .db import init_db
from .handlers import ME, router
from .memory import memory

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

COMMANDS = [
    BotCommand(command="help", description="Yordam"),
    BotCommand(command="remember", description="Eslab qolish"),
    BotCommand(command="memory", description="Xotirani ko'rish"),
    BotCommand(command="forget", description="Satrni o'chirish"),
    BotCommand(command="export", description="Xotirani yuklab olish"),
    BotCommand(command="chatid", description="Chat id"),
]


async def _prepare(bot: Bot) -> None:
    await init_db()
    await memory.load()
    me = await bot.get_me()
    ME["id"], ME["username"] = me.id, me.username or ""
    await bot.set_my_commands(COMMANDS)
    log.info("Bot @%s ready. Memory: %d facts. Model: %s", ME["username"], memory.count(), settings.model)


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
    setup_application(app, dp, bot=bot)
    web.run_app(app, host="0.0.0.0", port=settings.port)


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
