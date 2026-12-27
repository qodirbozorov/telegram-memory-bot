"""Telegram handlers: commands for the owner, and replies in private chats and groups."""
from __future__ import annotations

import asyncio
import json
import logging
import re

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message)
from aiogram.utils.chat_action import ChatActionSender

from . import access, account, agent, brain, deliver, md, media, tts, userbot, voice
from .config import settings
from .importer import parse_memory_file
from .db import set_setting
from .memory import (clear_history, memory, owner_style_examples, prune_history, recent_messages,
                     save_message)

log = logging.getLogger(__name__)
router = Router()
_background: set[asyncio.Task] = set()
ME = {"id": 0, "username": ""}  # filled at startup

HELP = """Men xotirasi bor Claude botman.

Faqat egasi uchun buyruqlar:
/remember <matn> - eslab qolish
/memory [so'z] - xotiradagi satrlar (faqat shaxsiy chatda)
/forget <id> - satrni o'chirish
/pin <id> - har doim ishlatiladigan qilish (/unpin)
/private <id> - faqat shaxsiy chatda ishlatish (/public)
/import - keyin .md, .txt yoki .json faylni yuboring (shaxsiy chatda faylning o'zini yuborsa ham bo'ladi)
/export - butun xotirani JSON qilib olish
/reset - shu chat tarixini tozalash (xotira qoladi)
/chatid - chat va foydalanuvchi id'si
/status - model, xotira hajmi
/allow @nom yoki id - boshqaga ham javob berish, /deny, /allowed - ro'yxat (istalgan chatda odamning xabariga reply qilib /allow yozsangiz ham bo'ladi)
/connect - Telegram akkauntingizni ulash, /sync - holat, /disconnect
/abduclaude on|off - istalgan chatda @abduclaude yoki #abduclaude yozsangiz, akkauntingizdan javob berish ("ovozli qilib jo'nat" desangiz, ovozli xabar)
/voice on|off|auto - ovozli javob
Ovozda emotsiya: "xafa ohangda ovozli ayt" yoki matn ichida [xo'rsinib], [kulib], [pichirlab]
/voices - ElevenLabs ovozlari, /voice_set <nomi> - tanlash, /voice_tune - eng o'xshash variantni tanlash

Rasm, stiker, aylana video, video, GIF yoki fayl yuboring (yoki ularga reply qiling) - ko'rib javob beraman.
Jadval, grafik, rasm, Excel, Word yoki PDF so'rasangiz, yasab yuboraman.

Guruhda: meni @mention qiling yoki xabarimga reply qiling."""


def _is_owner(m: Message) -> bool:
    return bool(m.from_user) and m.from_user.id == settings.owner_id


def _name(m: Message) -> str:
    u = m.from_user
    if not u:
        return "Unknown"
    return (u.full_name or u.username or str(u.id)).strip()


def _spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _background.add(t)
    t.add_done_callback(_background.discard)


async def _send_long(m: Message, text: str, reply: bool) -> None:
    """Plain text (lists for the owner); Claude's answers go through deliver.py."""
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or ["…"]
    for i, chunk in enumerate(chunks):
        if reply and i == 0 and m.chat.type != ChatType.PRIVATE:
            await m.reply(chunk)
        else:
            await m.answer(chunk)


def _group_allowed(m: Message) -> bool:
    return not settings.allowed_group_ids or m.chat.id in settings.allowed_group_ids


# ---------------- commands ----------------
@router.message(Command("start", "help"))
async def cmd_help(m: Message) -> None:
    # The owner gets the full help; people he allowed get a short line; everyone else is ignored.
    if _is_owner(m):
        await m.answer(HELP)
    elif m.from_user and (access.user_allowed(m.from_user) or access.chat_allowed(m.chat)
                          or (m.chat.type == ChatType.PRIVATE and _may_use_private(m))):
        await m.answer("Salom! Savolingizni yozing, rasm yoki ovozli xabar yuboring."
                       + ("" if m.chat.type == ChatType.PRIVATE else " Guruhda meni @mention qiling yoki xabarimga reply qiling."))


@router.message(Command("chatid"))
async def cmd_chatid(m: Message) -> None:
    # Open to anyone only until OWNER_ID is set (so the owner can find their id); then owner only.
    if settings.owner_id and not _is_owner(m):
        return
    await m.answer(f"chat_id: {m.chat.id}\nyour user id: {m.from_user.id if m.from_user else '?'}")


@router.message(Command("status"), F.from_user.id == settings.owner_id)
async def cmd_status(m: Message) -> None:
    db = "Postgres" if settings.database_url and not settings.database_url.startswith("sqlite") else "SQLite"
    await m.answer(
        f"Model: {settings.model}\nXotira: {memory.count()} satr ({db})\n"
        f"Rejim: {settings.mode}\nGuruh rejimi: {settings.group_mode}"
    )


@router.message(Command("remember"), F.from_user.id == settings.owner_id)
async def cmd_remember(m: Message, command: CommandObject) -> None:
    text = (command.args or "").strip()
    if not text and m.reply_to_message:
        text = m.reply_to_message.text or m.reply_to_message.caption or ""
    if not text:
        await m.answer("Masalan: /remember Men Samarqandda yashayman")
        return
    f = await memory.add(text, scope="owner", source="manual")
    await m.answer(f"Eslab qoldim (#{f.id})." if f else "Bu allaqachon xotirada bor.")


@router.message(Command("memory"), F.from_user.id == settings.owner_id)
async def cmd_memory(m: Message, command: CommandObject) -> None:
    if m.chat.type != ChatType.PRIVATE:
        await m.answer("Xotirani faqat shaxsiy chatda ko'rsataman.")
        return
    q = (command.args or "").strip()
    facts = memory.relevant(q, memory.all(), limit=50) if q else memory.all()[-50:]
    if not facts:
        await m.answer("Xotira bo'sh.")
        return
    lines = [
        f"#{f.id}{' 📌' if f.pinned else ''}{' 🔒' if f.private else ''} [{f.scope}] {f.content}"
        for f in facts
    ]
    await _send_long(m, f"{memory.count()} satrdan {len(facts)} tasi:\n\n" + "\n".join(lines), reply=False)


async def _by_id(m: Message, command: CommandObject):
    try:
        fid = int((command.args or "").strip().lstrip("#"))
    except ValueError:
        await m.answer("Id raqamini yozing, masalan: /forget 12")
        return None
    if not memory.get(fid):
        await m.answer(f"#{fid} topilmadi.")
        return None
    return fid


@router.message(Command("forget"), F.from_user.id == settings.owner_id)
async def cmd_forget(m: Message, command: CommandObject) -> None:
    fid = await _by_id(m, command)
    if fid and await memory.forget(fid):
        await m.answer(f"#{fid} o'chirildi.")


@router.message(Command("pin", "unpin", "private", "public"), F.from_user.id == settings.owner_id)
async def cmd_flags(m: Message, command: CommandObject) -> None:
    fid = await _by_id(m, command)
    if not fid:
        return
    c = command.command
    kw = {"pin": {"pinned": True}, "unpin": {"pinned": False},
          "private": {"private": True}, "public": {"private": False}}[c]
    await memory.update(fid, **kw)
    await m.answer(f"#{fid}: {c} ✓")


@router.message(Command("reset"), F.from_user.id == settings.owner_id)
async def cmd_reset(m: Message) -> None:
    await clear_history(m.chat.id)
    await m.answer("Shu chat tarixi tozalandi. Uzoq muddatli xotira joyida.")


@router.message(Command("export"), F.from_user.id == settings.owner_id, F.chat.type == ChatType.PRIVATE)
async def cmd_export(m: Message) -> None:
    data = [
        {"id": f.id, "scope": f.scope, "content": f.content, "pinned": f.pinned, "private": f.private}
        for f in memory.all()
    ]
    raw = json.dumps({"facts": data}, ensure_ascii=False, indent=2).encode()
    await m.answer_document(BufferedInputFile(raw, filename="memory-export.json"),
                            caption=f"{len(data)} satr. Shu faylni /import bilan qayta yuklash mumkin.")


IMPORT_EXT = (".md", ".txt", ".json", ".markdown")
_waiting_import: set[int] = set()  # chats where the owner sent /import and the file comes next


async def _import_document(m: Message, bot: Bot) -> None:
    doc = m.document
    if doc.file_size and doc.file_size > 2_000_000:
        await m.answer("Fayl juda katta (2 MB gacha).")
        return
    buf = await bot.download(doc)
    text = buf.read().decode("utf-8", errors="replace")
    parsed = parse_memory_file(text)
    added = 0
    for p in parsed:
        if await memory.add(p.content, scope="owner", source="import", pinned=p.pinned, private=p.private):
            added += 1
    await m.answer(f"Fayldan {len(parsed)} satr o'qildi, {added} tasi yangi qo'shildi. Jami: {memory.count()}.")


def _looks_like_memory_file(m: Message) -> bool:
    doc = m.document
    name = (doc.file_name or "").lower()
    return name.endswith(IMPORT_EXT) or (doc.mime_type or "").startswith(("text/", "application/json"))


def _for_memory(m: Message) -> bool:
    """A memory file (private chat, or right after /import). Every other file is answered like a normal message."""
    waiting = m.chat.id in _waiting_import
    if not (waiting or m.chat.type == ChatType.PRIVATE):
        return False
    return _looks_like_memory_file(m) or (waiting and media.ref_of(m).kind == "file")


@router.message(Command("import", "input"), F.from_user.id == settings.owner_id)
async def cmd_import(m: Message, bot: Bot) -> None:
    # /import as the caption of a file, or /import (or /input) alone and the file right after.
    if m.document:
        await _import_document(m, bot)
        return
    _waiting_import.add(m.chat.id)
    await m.answer("Xotira faylini (.md, .txt yoki .json) shu chatga yuboring, men uni yuklayman.")


@router.message(F.document, F.from_user.id == settings.owner_id, _for_memory)
async def on_owner_document(m: Message, bot: Bot) -> None:
    # Any memory file you send in private chat is imported, with or without a caption.
    # In a group only right after /import.
    if not _looks_like_memory_file(m):
        await m.answer("Bu .md, .txt yoki .json fayl emas. Xotira faylini yuboring.")
        return
    _waiting_import.discard(m.chat.id)
    await _import_document(m, bot)


# ---------------- who else the bot answers ----------------
@router.message(Command("allow"), F.from_user.id == settings.owner_id)
async def cmd_allow(m: Message, command: CommandObject) -> None:
    who = (command.args or "").strip()
    if not who and m.reply_to_message and m.reply_to_message.from_user:
        who = str(m.reply_to_message.from_user.id)
    if not who:
        await m.answer("Masalan: /allow @username, /allow 123456789 yoki guruh id'si -100123... "
                       "(guruhda kimningdir xabariga reply qilib /allow yozsangiz ham bo'ladi)")
        return
    try:
        e = await access.allow(who)
    except ValueError:
        await m.answer("Username (@nom) yoki raqamli id yozing.")
        return
    await m.answer(f"Endi javob beraman: {access.describe(e)}.\n"
                   "Shaxsiy chatda hamma xabariga, guruhda @mention yoki reply qilsa. "
                   "Odam bo'lsa, umumiy chatlaringizda #abduclaude yozganda akkauntingizdan ham javob beraman. "
                   "Sizning shaxsiy xotirangizni ko'rmaydi, buyruqlaringizni ishlata olmaydi.")


@router.message(Command("deny"), F.from_user.id == settings.owner_id)
async def cmd_deny(m: Message, command: CommandObject) -> None:
    try:
        e = await access.deny((command.args or "").strip())
    except ValueError:
        await m.answer("Masalan: /deny @username yoki /deny 123456789")
        return
    await m.answer(f"Olib tashlandi: {access.describe(e)}." if e else "Bu ro'yxatda yo'q. Ro'yxat: /allowed")


@router.message(Command("allowed"), F.from_user.id == settings.owner_id)
async def cmd_allowed(m: Message) -> None:
    items = access.entries()
    if not items:
        await m.answer("Hozir faqat sizga javob beraman. Qo'shish: /allow @username")
        return
    await m.answer("Javob beradiganlarim:\n" + "\n".join(f"- {access.describe(e)}" for e in items))


# ---------------- your own Telegram account (userbot) ----------------
@router.message(Command("connect"), F.from_user.id == settings.owner_id, F.chat.type == ChatType.PRIVATE)
async def cmd_connect(m: Message) -> None:
    if not userbot.configured():
        await m.answer("Avval Railway'da bot servisiga shu o'zgaruvchilarni qo'shing: "
                       + ", ".join(userbot.missing_vars())
                       + ". TG_API_ID va TG_API_HASH my.telegram.org > API development tools'da bo'ladi.")
        return
    old = userbot.LOGIN.pop("owner", None)
    if old:
        await old.cancel()
    userbot.LOGIN["owner"] = userbot.Login()
    await m.answer("Telegram akkauntingiz telefon raqamini yozing, masalan +998901234567. To'xtatish: /cancel")


@router.message(Command("cancel"), F.from_user.id == settings.owner_id)
async def cmd_cancel(m: Message) -> None:
    lg = userbot.LOGIN.pop("owner", None)
    if lg:
        await lg.cancel()
    await m.answer("To'xtatildi.")


@router.message(Command("disconnect"), F.from_user.id == settings.owner_id, F.chat.type == ChatType.PRIVATE)
async def cmd_disconnect(m: Message) -> None:
    had = await userbot.disconnect()
    await m.answer("Telegram akkauntingizdan chiqdim, sessiya o'chirildi. Saqlangan xabarlar bazada qoldi."
                   if had else "Akkaunt ulanmagan edi.")


@router.message(Command("sync"), F.from_user.id == settings.owner_id)
async def cmd_sync(m: Message, command: CommandObject) -> None:
    if (command.args or "").strip().lower() == "now":
        await m.answer("Oxirgi chatlardan xotiraga yozyapman...")
        try:
            n = await userbot.extract_facts()
        except Exception:  # noqa: BLE001
            log.exception("Manual fact extraction failed")
            await m.answer("Xotiraga yozishda xato bo'ldi.")
            return
        await m.answer(f"Tayyor: {n} ta yangi satr qo'shildi. Jami: {memory.count()}.")
        return
    await m.answer(await userbot.status_text())


@router.message(Command("abduclaude"), F.from_user.id == settings.owner_id)
async def cmd_account(m: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().lower()
    if arg in {"on", "off"}:
        await set_setting("account_replies", arg)
    on = await account.is_on()
    lines = [f"Akkauntingiz nomidan javob berish: {'yoqilgan' if on else 'o`chirilgan'}.",
             f"Akkaunt: {userbot.STATE['status']}"]
    if on:
        words = " yoki ".join(f"@{w}, #{w}" for w in settings.account_triggers)
        lines.append(f"Istalgan chatda {words} deb yozing. O'zingizga va /allow qilgan odamlaringizga ishlaydi "
                     f"(ularga soatiga {settings.account_guest_limit} tagacha javob).")
    lines.append("O'zgartirish: /abduclaude on | off")
    await m.answer("\n".join(lines))


def _login_waiting(m: Message) -> bool:
    lg = userbot.LOGIN.get("owner")
    return bool(lg and lg.step in {"phone", "code", "password"} and m.from_user
                and m.from_user.id == settings.owner_id and m.chat.type == ChatType.PRIVATE
                and m.text and not m.text.startswith("/"))


@router.message(_login_waiting)
async def on_login_step(m: Message) -> None:
    lg = userbot.LOGIN["owner"]
    text = m.text.strip()
    if lg.step in {"code", "password"}:
        try:
            await m.delete()  # never leave the code or password in the chat
        except Exception:  # noqa: BLE001
            pass
    try:
        if lg.step == "phone":
            answer = await lg.start(text)
        elif lg.step == "code":
            answer = await lg.code(text)
        else:
            answer = await lg.password(text)
    except Exception as e:  # noqa: BLE001
        log.warning("Telegram login step failed: %s", type(e).__name__)
        await lg.cancel()
        userbot.LOGIN.pop("owner", None)
        await m.answer(f"Ulanib bo'lmadi ({type(e).__name__}). /connect bilan qaytadan urinib ko'ring.")
        return
    if lg.step == "done":
        userbot.LOGIN.pop("owner", None)
    await m.answer(answer)


# ---------------- voice replies ----------------
async def _deliver(m: Message, bot: Bot, answer: str, files: list[tuple[str, bytes]], voice_reply: bool) -> list[str]:
    """Send the answer (as a voice note when wanted, and as text too if it is long or has a table) and the
    files. Returns the names of the files that were sent."""
    if voice_reply and answer:
        spoken, answer = answer, tts.without_tags(answer)
        try:
            async with ChatActionSender.record_voice(chat_id=m.chat.id, bot=bot):
                ogg = await tts.synthesize(spoken)
            file = BufferedInputFile(ogg, filename="javob.ogg")
            if m.chat.type == ChatType.PRIVATE:
                await m.answer_voice(file)
            else:
                await m.reply_voice(file)
            log.info("Voice reply sent (%d chars, voice %s, %d KB).", len(answer), tts.CURRENT["name"], len(ogg) // 1024)
            if len(answer) > settings.voice_text_too_over or md.needs_rich(answer):
                await deliver.text(m, answer, reply=False)
            return await deliver.everything(m, answer, files, send_text=False)
        except Exception:  # noqa: BLE001
            log.exception("Voice reply failed, sending text")
    return await deliver.everything(m, answer, files)


@router.message(Command("voice"), F.from_user.id == settings.owner_id)
async def cmd_voice(m: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().lower()
    if not tts.enabled():
        await m.answer("Ovozli javob uchun ELEVENLABS_API_KEY kerak.")
        return
    if arg in {"on", "off", "auto"}:
        await set_setting("voice_mode", arg)
    names = {"on": "doim ovozli", "off": "faqat matn", "auto": "ovozli xabarga ovoz bilan, so'rasangiz ovoz bilan"}
    current = await tts.mode()
    await m.answer(f"Ovozli javob: {current} ({names[current]}).\nOvoz: {tts.CURRENT['name'] or 'tanlanmagan'}\n"
                   f"Model: {settings.elevenlabs_tts_model}\n"
                   "O'zgartirish: /voice on | off | auto. Ovozlar: /voices. Sozlash: /voice_tune")


def _short(name: str, n: int = 24) -> str:
    return name if len(name) <= n else name[: n - 1] + "…"


@router.message(Command("voices"), F.from_user.id == settings.owner_id)
async def cmd_voices(m: Message) -> None:
    """Your own ElevenLabs voices first, then the built-in ones, with buttons to pick."""
    if not tts.enabled():
        await m.answer("Ovozli javob uchun ELEVENLABS_API_KEY kerak.")
        return
    try:
        voices = await tts.list_voices()
    except Exception:  # noqa: BLE001
        log.exception("Listing voices failed")
        await m.answer("ElevenLabs'dan ovozlar ro'yxatini ola olmadim.")
        return
    own = [v for v in voices if v["category"] in tts.OWN_CATEGORIES]
    stock = [v for v in voices if v["category"] not in tts.OWN_CATEGORIES][:40]

    def line(v: dict) -> str:
        mark = "✓ " if v["voice_id"] == tts.CURRENT["voice_id"] else "- "
        return mark + v["name"] + (f" ({v['info']})" if v["info"] else "")

    parts = [f"Hozirgi ovoz: {tts.CURRENT['name'] or 'tanlanmagan'} (model {settings.elevenlabs_tts_model})"]
    parts.append("Sizning ovozlaringiz:\n" + ("\n".join(line(v) for v in own) if own else "(yo'q)"))
    if stock:
        parts.append("ElevenLabs tayyor ovozlari:\n" + "\n".join(line(v) for v in stock))
    parts.append("Pastdagi tugma bilan tanlang (yoki /voice_set <nomi>).")

    buttons = [InlineKeyboardButton(text=("👤 " if v in own else "") + _short(v["name"]),
                                    callback_data=f"vs:{v['voice_id']}") for v in own + stock]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)][:50]
    await _send_long(m, "\n\n".join(parts), reply=False)
    if rows:
        await m.answer("Ovozni tanlang:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("vs:"))
async def on_voice_pick(cb: CallbackQuery) -> None:
    if not cb.from_user or cb.from_user.id != settings.owner_id:
        await cb.answer()
        return
    try:
        v = await tts.set_voice(cb.data[3:])
    except Exception:  # noqa: BLE001
        log.exception("Setting voice failed")
        await cb.answer("ElevenLabs bilan bog'lana olmadim.", show_alert=True)
        return
    if not v:
        await cb.answer("Bu ovoz topilmadi.", show_alert=True)
        return
    await cb.answer(f"Endi ovoz: {v['name']}")
    if cb.message:
        await cb.message.answer(f"Endi ovoz: {v['name']}. Sinash uchun \"ovozli javob ber: salom\" deb yozing.")


@router.message(Command("voice_set"), F.from_user.id == settings.owner_id)
async def cmd_voice_set(m: Message, command: CommandObject) -> None:
    name = (command.args or "").strip()
    if not name:
        await m.answer("Masalan: /voice_set Abduqodir. Ro'yxat: /voices")
        return
    try:
        v = await tts.set_voice(name)
    except Exception:  # noqa: BLE001
        log.exception("Setting voice failed")
        await m.answer("ElevenLabs bilan bog'lana olmadim.")
        return
    await m.answer(f"Endi ovoz: {v['name']}." if v else "Bunday ovoz topilmadi. Ro'yxat: /voices")


TUNE_TEXT = ("Assalomu alaykum! Bugun sizga oddiy bir kun haqida gapirib bermoqchiman. Shoshilmasdan, xotirjam, "
             "juda yaqin do'stim bilan suhbatlashayotgandek.")
TUNE_NAMES = {"a": "1. ElevenLabs saytidagi standart", "b": "2. Ovozingizga eng yaqin", "c": "3. Jonliroq"}


@router.message(Command("voice_tune"), F.from_user.id == settings.owner_id)
async def cmd_voice_tune(m: Message, command: CommandObject, bot: Bot) -> None:
    """The same text with each v4 setting, and buttons to keep the one that sounds best."""
    if not tts.enabled() or not tts.CURRENT["voice_id"]:
        await m.answer("Avval /voices bilan ovoz tanlang.")
        return
    if not settings.elevenlabs_tts_model.startswith("eleven_v4"):
        await m.answer(f"Bu sozlash faqat eleven_v4 uchun, hozirgi model: {settings.elevenlabs_tts_model}.")
        return
    text = (command.args or "").strip()[:400] or TUNE_TEXT
    try:
        async with ChatActionSender.record_voice(chat_id=m.chat.id, bot=bot):
            made = [await tts.synthesize(text, tuned) for tuned in tts.TUNES.values()]
    except Exception:  # noqa: BLE001
        log.exception("Voice samples failed")
        await m.answer("Namunalarni yasab bo'lmadi. ElevenLabs kreditini tekshiring.")
        return
    for key, ogg in zip(tts.TUNES, made):
        await m.answer_voice(BufferedInputFile(ogg, filename=f"{key}.ogg"), caption=TUNE_NAMES[key])
    row = [InlineKeyboardButton(text=TUNE_NAMES[k][0], callback_data=f"vt:{k}") for k in tts.TUNES]
    await m.answer("Qaysi biri sizga eng o'xshaydi?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]))


@router.callback_query(F.data.startswith("vt:"))
async def on_tune_pick(cb: CallbackQuery) -> None:
    key = (cb.data or "")[3:]
    if not cb.from_user or cb.from_user.id != settings.owner_id or key not in tts.TUNES:
        await cb.answer()
        return
    await set_setting("voice_tune", key)
    await cb.answer("Saqlandi")
    if cb.message:
        await cb.message.answer(f"Endi shu variantda gapiraman: {TUNE_NAMES[key]}.")


# ---------------- normal messages ----------------
def _mentions_me(m: Message, text: str) -> bool:
    uname = ME["username"].lower()
    low = text.lower()
    if uname and f"@{uname}" in low:
        return True
    r = m.reply_to_message
    if r and r.from_user and r.from_user.id == ME["id"]:
        return True
    return any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", low) for n in settings.bot_names)


def _may_use_private(m: Message) -> bool:
    uid = m.from_user.id
    return (uid == settings.owner_id or settings.allow_others_private or uid in settings.allowed_user_ids
            or access.user_allowed(m.from_user))


def _allowed_here(m: Message) -> bool:
    """Someone the owner allowed with /allow, or anyone in a group he allowed."""
    return access.user_allowed(m.from_user) or access.chat_allowed(m.chat)


_albums: dict[tuple[int, str], list[Message]] = {}
ALBUM_WAIT = 1.0  # seconds without a new picture before an album counts as complete


async def _collect_album(m: Message) -> list[Message] | None:
    """Telegram sends an album as separate messages. The first call returns them all, the others None."""
    key = (m.chat.id, m.media_group_id)
    if key in _albums:
        _albums[key].append(m)
        return None
    _albums[key] = [m]
    seen = 0
    while seen != len(_albums[key]):
        seen = len(_albums[key])
        await asyncio.sleep(ALBUM_WAIT)
    return sorted(_albums.pop(key), key=lambda x: x.message_id)


@router.message(media.is_media)
async def on_media(m: Message, bot: Bot) -> None:
    """Photos, stickers, round videos, videos, GIFs and files, with or without a caption, alone or as an album."""
    if not m.from_user or m.from_user.is_bot:
        return
    group = [m]
    if m.media_group_id:
        group = await _collect_album(m)
        if group is None:
            return
    main = next((x for x in group if x.caption), group[0])
    await access.observe(main.from_user, main.chat)
    await _handle_text(main, bot, (main.caption or "").strip(), refs=[media.ref_of(x) for x in group])


@router.message(F.location | F.venue | F.contact | F.poll | F.dice)
async def on_other(m: Message, bot: Bot) -> None:
    if not m.from_user or m.from_user.is_bot:
        return
    await access.observe(m.from_user, m.chat)
    await _handle_text(m, bot, media.describe_other(m))


@router.message(F.text | F.caption)
async def on_message(m: Message, bot: Bot) -> None:
    text = (m.text or m.caption or "").strip()
    if not text or not m.from_user or m.from_user.is_bot:
        return
    if text.startswith("/"):
        return  # unknown command or a command meant for another bot
    await access.observe(m.from_user, m.chat)
    await _handle_text(m, bot, text)


@router.message(F.voice | F.audio)
async def on_voice(m: Message, bot: Bot) -> None:
    """Voice notes and audio files: transcribe, then answer like a text message."""
    if not m.from_user or m.from_user.is_bot:
        return
    await access.observe(m.from_user, m.chat)
    is_private = m.chat.type == ChatType.PRIVATE
    is_owner = m.from_user.id == settings.owner_id
    if is_private:
        if not _may_use_private(m):
            return
    else:
        if not _group_allowed(m):
            return
        r = m.reply_to_message
        replied_to_me = bool(r and r.from_user and r.from_user.id == ME["id"])
        mode = settings.group_mode
        # A voice can't @mention the bot, so in groups only voices that reply to the bot are transcribed
        # (or every voice when GROUP_MODE=all). This keeps ElevenLabs costs down.
        if not (mode == "all" or (replied_to_me and (mode == "mention" or is_owner or _allowed_here(m)))):
            return

    if not settings.elevenlabs_api_key:
        await m.reply("Ovozli xabarlarni tinglash hali sozlanmagan (ELEVENLABS_API_KEY yo'q). Hozircha matn bilan yozing.")
        return

    sound = m.voice or m.audio
    if sound.duration and sound.duration > settings.voice_max_seconds:
        await m.reply(f"Ovozli xabar juda uzun ({sound.duration} s). {settings.voice_max_seconds} soniyagacha yuboring.")
        return
    if m.voice:
        filename, mime = "voice.ogg", m.voice.mime_type or "audio/ogg"
    else:
        filename, mime = m.audio.file_name or "audio.mp3", m.audio.mime_type or "audio/mpeg"

    try:
        async with ChatActionSender.typing(chat_id=m.chat.id, bot=bot):
            buf = await bot.download(sound)
            text = await voice.transcribe(buf.read(), filename=filename, mime=mime)
    except Exception:  # noqa: BLE001
        log.exception("Voice transcription failed")
        await m.reply("Ovozli xabarni matnga o'gira olmadim. Birozdan keyin qayta yuboring yoki matn bilan yozing.")
        return
    if not text:
        await m.reply("Ovozli xabarda gap eshitilmadi.")
        return
    caption = (m.caption or "").strip()
    full = f"{caption}\n{text}" if caption else text
    await _handle_text(m, bot, full, from_voice=True)


async def _handle_text(m: Message, bot: Bot, text: str, from_voice: bool = False,
                       refs: list[media.Ref] | None = None) -> None:
    is_private = m.chat.type == ChatType.PRIVATE
    speaker_id = m.from_user.id
    speaker = _name(m)
    is_owner = speaker_id == settings.owner_id

    if is_private:
        if not _may_use_private(m):
            return
        should_reply = True
    elif from_voice:
        should_reply = True  # on_voice already decided this voice is meant for the bot
    else:
        if not _group_allowed(m):
            return
        mode = settings.group_mode
        should_reply = (mode == "all" or (_mentions_me(m, text)
                                          and (mode == "mention" or is_owner or _allowed_here(m))))

    if not should_reply:
        # Keep group context even when not replying (the bot sees everything only if privacy mode is off).
        # Nothing is downloaded or transcribed for these.
        message_id = await save_message(m.chat.id, speaker_id, speaker, "user",
                                        f"{media.label(refs or [])} {text}".strip())
        await media.save_refs(message_id, m.chat.id, refs or [])
        return
    async with ChatActionSender.typing(chat_id=m.chat.id, bot=bot):
        await _answer(m, bot, text, from_voice, list(refs or []), speaker, is_private, is_owner)


async def _answer(m: Message, bot: Bot, asked: str, from_voice: bool, refs: list[media.Ref],
                  speaker: str, is_private: bool, is_owner: bool) -> None:
    """asked: what the person wrote or said. refs: what they sent with it."""
    speaker_id = m.from_user.id
    said = [t for t in await asyncio.gather(*(media.speech(bot, r) for r in refs)) if t]
    marks = "[ovozli xabar]" if from_voice else media.label(refs)
    if said and all(r.kind == "round" for r in refs) and not asked:
        asked, from_voice, said = "\n".join(said), True, []  # talking into a round video = a voice message
    text = f"{marks} {asked}".strip()
    if said:
        text += "\n(videoda aytilgan gap: " + " / ".join(said) + ")"
    replied = media.ref_of(m.reply_to_message)
    if replied:  # a question written as a reply to a picture, video, voice or file
        refs.append(replied)
        heard = await media.speech(bot, replied)
        text = (f"[javob berilgan xabar: {media.label([replied])[1:-1]}"
                + (f", unda aytilgan gap: {heard}" if heard else "") + f"] {text}")

    message_id = await save_message(m.chat.id, speaker_id, speaker, "user", text)
    await media.save_refs(message_id, m.chat.id, refs)

    history = await recent_messages(m.chat.id)
    participants = {h.user_id for h in history if h.user_id}
    visible = memory.visible(chat_id=m.chat.id, is_private=is_private,
                             speaker_id=speaker_id, participant_ids=participants)
    query = " ".join(h.text for h in history[-6:])
    facts = memory.relevant(query, visible)
    tg_snips = []
    if is_private and is_owner and asked:
        try:
            tg_snips = await userbot.snippets_for(asked)
        except Exception:  # noqa: BLE001
            log.exception("Telegram snippet search failed")

    seen = await media.for_reply(bot, [h.id for h in history], message_id)
    visual = [r for r in refs if r.kind in media.VISUAL]
    if visual and len(visual) == len(refs) and not seen.blocks.get(message_id) and not said and not from_voice:
        big = any(r.size > media.MAX_FILE_BYTES for r in visual)
        await m.reply("Bu fayl 20 MB dan katta, Telegram botlarga bunday faylni ochishga ruxsat bermaydi. "
                      "Qisqartirib yoki siqib yuboring." if big else "Buni ocholmadim. Boshqa formatda qayta yuborib ko'ring.")
        return

    voice_reply = await tts.want_voice(asked, from_voice, with_media=bool(refs))
    prompt = dict(chat_title=m.chat.title, is_private=is_private, speaker=speaker,
                  speaker_is_owner=is_owner, facts=facts, voice_reply=voice_reply,
                  voice_available=tts.enabled() and bool(tts.CURRENT["voice_id"]),
                  style_examples=await owner_style_examples(), telegram_snippets=tg_snips,
                  has_media=bool(seen.blocks))
    messages = brain.build_messages(history, is_private, seen.blocks)

    try:
        reply = await agent.ask(str(m.chat.id), bot, prompt, messages, seen.files)
    except Exception:  # noqa: BLE001 - tell the user instead of going silent
        log.exception("Claude call failed")
        await m.reply("Hozir javob bera olmadim (API xatosi). Birozdan keyin qayta yozing.")
        return

    answer = agent.clean(reply.text)
    if not answer and not reply.files:
        answer = "…"
    sent = await _deliver(m, bot, answer, reply.files, voice_reply)
    if voice_reply:
        answer = tts.without_tags(answer)  # [sighs] is for the voice, not for the history
    stored = (f"[yuborildi: {', '.join(sent)}] " if sent else "") + answer
    await save_message(m.chat.id, ME["id"], "assistant", "assistant", stored.strip())
    _spawn(prune_history(m.chat.id))

    if (asked if refs else len(text) >= 12):
        related = memory.relevant(text, visible, limit=20)
        _spawn(brain.learn(
            exchange=[f"{speaker}: {text}", f"Assistant: {answer[:1500]}"],
            speaker_id=speaker_id, speaker_name=speaker, chat_id=m.chat.id,
            is_private=is_private, related=related,
        ))
