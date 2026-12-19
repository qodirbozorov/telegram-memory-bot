"""Turn a pasted memory file (Markdown, plain text or JSON) into facts."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

TAG = re.compile(r"\[(stated|inferred|confirmed|proposed|cowork|chat|backfill)[^\]]*\]\s*", re.I)
BULLET = re.compile(r"^\s*(?:[-*•+]|\d+[.)])\s+")


@dataclass
class ParsedFact:
    content: str
    pinned: bool = False
    private: bool = False


def _clean(line: str) -> ParsedFact | None:
    pinned = private = False
    line = BULLET.sub("", line).strip()
    if line.startswith("!"):
        pinned, line = True, line[1:].strip()
    for marker in ("[pin]", "[pinned]"):
        if marker in line.lower():
            pinned = True
            line = re.sub(re.escape(marker), "", line, flags=re.I)
    if "[private]" in line.lower():
        private = True
        line = re.sub(r"\[private\]", "", line, flags=re.I)
    line = TAG.sub("", line).strip(" -")
    line = " ".join(line.split())
    if len(line) < 3:
        return None
    return ParsedFact(line[:1000], pinned, private)


def _from_json(data) -> list[ParsedFact]:
    out: list[ParsedFact] = []
    if isinstance(data, str):
        f = _clean(data)
        return [f] if f else []
    if isinstance(data, list):
        for item in data:
            out += _from_json(item)
        return out
    if isinstance(data, dict):
        for key in ("content", "text", "fact", "memory", "value"):
            if isinstance(data.get(key), str):
                f = _clean(data[key])
                if f:
                    f.pinned = f.pinned or bool(data.get("pinned"))
                    f.private = f.private or bool(data.get("private"))
                    out.append(f)
                return out
        for key in ("facts", "memories", "memory", "items", "data"):
            if key in data:
                return _from_json(data[key])
    return out


def parse_memory_file(text: str) -> list[ParsedFact]:
    text = text.lstrip("\ufeff")
    stripped = text.strip()
    if stripped[:1] in "[{":
        try:
            return _from_json(json.loads(stripped))
        except json.JSONDecodeError:
            pass

    facts: list[ParsedFact] = []
    lines = text.splitlines()
    # Skip YAML front matter (--- ... ---) as in Claude memory files.
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                lines = lines[i + 1:]
                break
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith("```") or set(s) <= {"-", "=", "*"}:
            continue
        f = _clean(s)
        if f:
            facts.append(f)
    return facts
