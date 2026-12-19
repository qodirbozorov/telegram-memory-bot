"""Load facts from a file into the bot's memory database.

    python import_memory.py memory.md
    python import_memory.py claude-memory.json --pin      (mark every line as always-used)

Uses the same DATABASE_URL as the bot, so you can run it on your PC against the cloud database.
"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from bot.db import init_db
from bot.importer import parse_memory_file
from bot.memory import memory


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--pin", action="store_true", help="always include these lines in the prompt")
    ap.add_argument("--private", action="store_true", help="use these lines only in your private chat")
    args = ap.parse_args()

    await init_db()
    await memory.load()
    before = memory.count()
    for path in args.files:
        parsed = parse_memory_file(path.read_text(encoding="utf-8", errors="replace"))
        added = 0
        for p in parsed:
            if await memory.add(p.content, scope="owner", source="import",
                                pinned=p.pinned or args.pin, private=p.private or args.private):
                added += 1
        print(f"{path.name}: {len(parsed)} lines read, {added} new")
    print(f"Memory: {before} -> {memory.count()} facts")


if __name__ == "__main__":
    asyncio.run(main())
