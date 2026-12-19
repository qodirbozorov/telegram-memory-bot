# Telegram bot with Claude and its own memory

A Telegram bot that talks through Claude (Anthropic API) in your private chat and in group chats,
and keeps its **own long-term memory in a Postgres database**. The memory does not depend on the
API key: change the key whenever you want and nothing is lost.

How the memory works:
- Every fact is one line in the `facts` table (Postgres, or SQLite on your PC).
- For each message the bot picks the most relevant lines (pinned lines + lines that share words
  with the conversation + the newest ones) and puts them in Claude's prompt.
- After it answers you, a second short Claude call decides whether anything new is worth
  remembering, and adds or updates lines. By default it only learns from **your** messages.
- The last 20 messages of each chat are kept too, so it follows the conversation.
- You can load a starting memory from a file (Markdown, text or JSON), see "Load your memory".

---

## 0. Deploy on Railway (what is running now)

The Railway project `telegram-memory-bot` has one service, `bot`, built from this repo's
Dockerfile on every push to `main`. Its public address is set as `WEBHOOK_URL`, so Telegram
sends updates there (webhook mode). The bot also reads `RAILWAY_PUBLIC_DOMAIN` if `WEBHOOK_URL`
is empty.

Already set on the service: `BOT_MODE`, `WEBHOOK_URL`, `WEBHOOK_SECRET`, `PORT=8000` and the
defaults below. Fill these in yourself on the service's **Variables** page:

| Variable | Where it comes from |
|---|---|
| `TELEGRAM_BOT_TOKEN` | @BotFather |
| `ANTHROPIC_API_KEY` | console.anthropic.com |
| `DATABASE_URL` | Supabase → Connect → Session pooler URI, with your database password in it |
| `ELEVENLABS_API_KEY` | elevenlabs.io → API keys (for voice messages) |
| `OWNER_ID` | send the bot `/chatid`, copy "your user id" |

Answers only you: `GROUP_MODE=owner` (in groups it replies only when you @mention it or reply to
it), private chats are yours only (`ALLOW_OTHERS_PRIVATE=false`), and it learns only from you.
Until `OWNER_ID` is set it answers nobody except `/chatid`; after that `/chatid` is yours too.

Railway redeploys after you save variables. Check **Deployments → Logs** for `Bot @... ready`.

## Answering other people (/allow)

By default the bot answers only you. `/allow @username`, `/allow <user id>` or `/allow <group id>`
adds someone (or a whole group); in a group you can also reply to a person's message with `/allow`.
`/deny` removes, `/allowed` lists. The list lives in the database. A @username gets its id the first
time that person or group writes (bots can't look usernames up).

- Private chat: the bot answers an allowed person's every message.
- Groups: it answers an allowed person (or anyone in an allowed group) when they @mention the bot or
  reply to its message. That works with Telegram's group privacy mode on. Only if you want it to
  react to its name without @ (`BOT_NAMES`) or to everything (`GROUP_MODE=all`) do you need to turn
  privacy off in @BotFather (/setprivacy) or make the bot a group admin.
- In groups with privacy mode on, write commands as `/allow@your_bot_name`.
- Allowed people never see your private memory lines, can't use owner commands, and the bot doesn't
  learn facts about you from them. MCP tools: `allow_contact`, `deny_contact`, `list_allowed`.

## Voice messages

Voice notes, audio files and round videos are sent to ElevenLabs Speech-to-Text (`scribe_v2`),
the language is detected automatically, and the text is answered like a normal message (it is
saved in the history as `[ovozli xabar] ...`). Without `ELEVENLABS_API_KEY` the bot replies that
voice isn't set up.

- Private chat: every voice from you (or allowed users) is transcribed.
- Groups: only voices that **reply to the bot's message** are transcribed (every voice if
  `GROUP_MODE=all`), because a voice can't @mention the bot and each transcription costs credits.
- `VOICE_LANGUAGE=uz` forces a language, `VOICE_MAX_SECONDS` (default 600) caps the length,
  `ELEVENLABS_STT_MODEL` changes the model.

## Voice replies

With `ELEVENLABS_API_KEY` set, the bot can answer with a voice note (ElevenLabs text-to-speech,
model `eleven_v3`, which speaks Uzbek and Russian). At start it uses `ELEVENLABS_VOICE_ID` if set,
otherwise the voice you chose with `/voice_set`, otherwise your own saved (cloned/generated)
voice from your ElevenLabs account. The log shows which voice it picked, by name.

- `/voice auto` (default): voice reply when you send a voice message or ask for one
  ("ovozli javob ber", "голосом"); `/voice on`: always; `/voice off`: never.
- `/voices` lists your voices, `/voice_set <name>` picks one.
- Replies longer than `VOICE_TEXT_TOO_OVER` characters (700) also come as text.
- The Dockerfile installs ffmpeg to turn the audio into a Telegram voice note.

## MCP connector (Claude can read and edit the memory)

The same service answers MCP at `/mcp` (streamable HTTP, JSON replies). Tools: `search_memory`,
`list_memory`, `add_memory`, `delete_memory`, `get_chat_history`, `send_voice_message` (voice note
to the owner only). It is protected by `MCP_AUTH_TOKEN` (on Railway it is generated with
`${{ secret(48) }}`, so nobody types it). Claude's custom connectors can't send headers, so the
token goes in the address:

    https://<your-railway-domain>/mcp/<MCP_AUTH_TOKEN>

Copy the token from the service's Variables page (eye icon) and add the address in Claude under
Settings > Connectors > Add custom connector. Other clients can call `/mcp` with
`Authorization: Bearer <token>`. Treat the address like a password.

---

## 1. Deploy on Koyeb (free, webhook mode)

What Koyeb's free plan gives (checked on koyeb.com on Dec 18, 2026):
- One free web service per account: 512 MB RAM, 0.1 vCPU, 2 GB disk, Frankfurt or Washington D.C.
- It **sleeps after 1 hour without traffic**. That's why this bot uses a webhook: a Telegram
  message is an HTTP request, it wakes the service up. The first reply after a sleep is slower.
- No persistent disk on the free instance, so the memory **must** be in an outside Postgres.
- One free Postgres database: 1 GB, but only **5 hours of active compute per month** (it sleeps
  after 5 minutes idle). For a bot you use every day that can run out, so a free Postgres from
  **Neon** or **Supabase** is the safer choice. The Koyeb database works for trying it out.
- Koyeb asks for a payment card at sign-up (a temporary $29 hold to verify it). The free
  service itself is never charged.

### Steps

1. **Create the bot** in Telegram with @BotFather → `/newbot` → copy the token.
   For the bot to see all group messages (better context), send @BotFather
   `/setprivacy` → your bot → **Disable**. With privacy on it still answers mentions and replies.

2. **Get a free Postgres database.** Supabase is the default here (Neon or a Koyeb Database
   service work too). The bot creates its tables on first start if they are missing.

   **Supabase** (free plan, project in Frankfurt next to the Koyeb service):
   1. supabase.com → your project. If you didn't set the database password yourself, set one:
      **Project Settings → Database → Reset database password**. Use only letters and digits,
      so it needs no escaping inside the URL. Keep it somewhere safe.
   2. Press **Connect** at the top of the project page → **Connection string** → type **URI** →
      method **Session pooler**. Copy the string. It looks like
      `postgresql://postgres.<project-ref>:[YOUR-PASSWORD]@aws-0-eu-central-1.pooler.supabase.com:5432/postgres`
      (the exact host may differ slightly; copy yours).
   3. Replace `[YOUR-PASSWORD]` (brackets included) with your password. That whole line is
      `DATABASE_URL`. Use the Session pooler, not "Direct connection": the direct address is
      IPv6-only and Koyeb can't reach it. The Transaction pooler (port 6543) also works.
   4. Supabase pauses a free project after about a week with no activity. A bot you use daily
      keeps it awake; if it does pause, press **Restore project** in the dashboard. Memory is kept.

   Other providers: copy their connection string, e.g.
   `postgresql://user:password@host:5432/db?sslmode=require`.

3. **Put this folder in a GitHub repo** (private is fine). `.env` is git-ignored, never commit it.
   ```
   git init && git add . && git commit -m "telegram memory bot"
   git remote add origin https://github.com/<you>/telegram-memory-bot.git
   git push -u origin main
   ```

4. **Koyeb → Create Web Service → GitHub** → pick the repo.
   - Builder: **Dockerfile** (the repo has one; a Procfile is there too if you prefer the buildpack).
   - Instance: **Free**. Region: Frankfurt.
   - Exposed port: **8000**, HTTP, path `/`. Health check: TCP or HTTP `/` on 8000.
   - Environment variables (put the keys in Koyeb **Secrets** and reference them as
     `{{ secret.NAME }}`):

     | Name | Value |
     |---|---|
     | `TELEGRAM_BOT_TOKEN` | token from BotFather |
     | `ANTHROPIC_API_KEY` | your Claude API key |
     | `DATABASE_URL` | the Postgres connection string |
     | `WEBHOOK_SECRET` | a long random string, e.g. output of `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
     | `OWNER_ID` | your Telegram id (see step 6; can be added after the first deploy) |

     `WEBHOOK_URL` is not needed on Koyeb: the bot builds it from `KOYEB_PUBLIC_DOMAIN`.

5. **Deploy.** In the logs you should see `Webhook set: https://<app>.koyeb.app/telegram/***`.
   The bot registers the webhook with Telegram itself on every start. To check it, open
   `https://api.telegram.org/bot<TOKEN>/getWebhookInfo` in a browser.

6. **Your owner id:** send the bot `/chatid` in private chat. Put the "your user id" number into
   `OWNER_ID` on Koyeb and redeploy. Until then the bot answers only `/chatid`.

7. Talk to it in private chat. Add it to a group and mention it (`@yourbot ...`) or reply to its
   message.

**Changing the API key:** edit `ANTHROPIC_API_KEY` in Koyeb and redeploy. Memory stays in Postgres.

---

## 2. Run on your Windows PC (polling)

Needs Python 3.11+ from python.org (tick "Add to PATH").

1. Double-click `run_windows.bat`. The first time it creates `.venv`, installs packages and opens
   `.env` in Notepad. Fill in `TELEGRAM_BOT_TOKEN`, `ANTHROPIC_API_KEY`, `OWNER_ID`.
   Leave `DATABASE_URL` empty to keep memory in `data\memory.db`, or paste the same Postgres
   string as on Koyeb to share one memory.
2. Run `run_windows.bat` again. It runs in polling mode, no public address needed.

By hand:
```
py -3 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env      (then edit it)
set BOT_MODE=polling
python -m bot
```

Run one copy at a time. Polling on your PC removes the webhook, so the Koyeb copy stops getting
messages until it restarts (each start sets the webhook again).

A Linux server works the same way; `deploy/telegram-memory-bot.service` is a systemd unit for it.

---

## Load your memory

Claude's account memory (claude.ai) has no API, so the bot can't read it directly. Seed it once:

1. In claude.ai, ask: *"Write everything you remember about me as a bullet list, one fact per line."*
2. Save the answer as `memory.md` (see `memory.example.md` for the format:
   `!` at the start = always used, `[private]` = only in your private chat).
3. Load it, either way:
   - send the file to the bot in private chat with the caption `/import`, or
   - from your PC, with `DATABASE_URL` in `.env` pointing at the same database:
     `python import_memory.py memory.md`

JSON works too: a list of strings, or `{"facts": [{"content": "...", "pinned": true}]}`.
`/export` gives you the whole memory as JSON, which `/import` can load again.

## Commands (owner only)

| Command | What it does |
|---|---|
| `/remember <text>` | save a line (or reply to a message with `/remember`) |
| `/memory [word]` | list lines, or the ones matching a word (private chat only) |
| `/forget <id>` | delete a line |
| `/pin <id>`, `/unpin <id>` | always include a line in the prompt |
| `/private <id>`, `/public <id>` | use a line only in your private chat |
| `/import` | caption on a .md/.txt/.json file |
| `/export` | download memory as JSON |
| `/reset` | clear this chat's short-term history (long-term memory stays) |
| `/status` | model, memory size, mode |
| `/chatid` | chat id and your user id (anyone until `OWNER_ID` is set) |

## Defaults I picked (all in `.env`)

- **Model:** `claude-opus-5-5`, effort `low` for chat and for the memory step. Set `CLAUDE_MODEL`
  to `claude-sonnet-5-5` or `claude-haiku-5-5` to spend less, or raise `CHAT_EFFORT` for harder questions.
  Each answered message is two API calls (reply + memory check; the second is skipped for very
  short messages).
- **Refusal fallback** is on (`USE_FALLBACKS=true`): if the model declines a request, the API
  retries it on a fallback model in the same call. If your account doesn't accept it, the bot
  turns it off by itself.
- **Groups:** `GROUP_MODE=mention`, it answers when @mentioned, when someone replies to it, or when
  called by a name in `BOT_NAMES`. `owner` = only you can call it; `all` = every message (costly).
  Limit it to certain groups with `ALLOWED_GROUP_IDS`.
- **Private chats:** only you. Others are ignored unless `ALLOW_OTHERS_PRIVATE=true`, so nobody
  else spends your API credits.
- **Learning:** only from your messages (`LEARN_FROM=owner`). In groups it may also save facts
  about that group.
- **Privacy in groups:** facts about you are used, but the bot is told not to share personal
  details (phone, address, health, money, relationships) with others unless you ask in that chat.
  Mark sensitive lines `[private]` or use `/private <id>` to keep them out of groups entirely.
  Only you can make it remember or forget; other people's requests are treated as normal chat.

## Files

```
bot/__main__.py   start-up, webhook server (aiohttp) or polling
bot/handlers.py   Telegram commands and replies
bot/brain.py      prompt building and the "what to remember" step
bot/memory.py     fact storage, relevance search, chat history
bot/llm.py        Claude API calls
bot/voice.py      voice messages -> text (ElevenLabs)
bot/tts.py        voice replies (ElevenLabs text-to-speech + ffmpeg)
bot/mcp_core.py   MCP protocol (JSON-RPC)
bot/mcp_server.py MCP tools and the /mcp endpoint
bot/db.py         tables, Postgres/SQLite connection
bot/importer.py   reads .md/.txt/.json memory files
import_memory.py  command-line import
Dockerfile, Procfile   for Railway / Koyeb
```
