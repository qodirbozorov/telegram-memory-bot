"""Claude's Markdown -> Telegram.

Tables, headings, checklists and long answers go out as Telegram "rich messages" (Bot API 10.1+), which
show them natively. Everything else is a normal message in Telegram's HTML, so short chat replies look
like short chat replies. If Telegram refuses either, the next simpler form is used.
"""
from __future__ import annotations

import html
import re

FENCE = re.compile(r"^[ \t]*```[ \t]*([\w+#.-]*)[^\n]*\n(.*?)(?:\n[ \t]*```[ \t]*$|\Z)", re.M | re.S)
INLINE_CODE = re.compile(r"(`+)(.+?)\1", re.S)
TABLE_RULE = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$")
HEADING = re.compile(r"^[ \t]*(#{1,6})[ \t]+(.+?)[ \t]*#*$")
TASK = re.compile(r"^[ \t]*[-*+] \[[ xX]\] ", re.M)
LIST_ITEM = re.compile(r"^[ \t]*([-*+]|\d{1,3}[.)])[ \t]+")
IMAGE = re.compile(r"!\[([^\]\n]*)\]\(([^)\n]+)\)")
RICH_LIMIT = 30_000   # Telegram allows 32768
PLAIN_LIMIT = 3_500   # Telegram allows 4096


def _outside_code(text: str, fn) -> str:
    """Apply fn to everything except fenced and inline code."""
    out, pos = [], 0
    for m in FENCE.finditer(text):
        out += [_outside_inline(text[pos:m.start()], fn), m.group(0)]
        pos = m.end()
    out.append(_outside_inline(text[pos:], fn))
    return "".join(out)


def _outside_inline(text: str, fn) -> str:
    out, pos = [], 0
    for m in INLINE_CODE.finditer(text):
        out += [fn(text[pos:m.start()]), m.group(0)]
        pos = m.end()
    out.append(fn(text[pos:]))
    return "".join(out)


def _table_at(lines: list[str], i: int) -> bool:
    return ("|" in lines[i] and i + 1 < len(lines) and "|" in lines[i + 1]
            and bool(TABLE_RULE.match(lines[i + 1])))


def needs_rich(text: str) -> bool:
    bare = FENCE.sub("", text)
    lines = bare.split("\n")
    return (len(text) > PLAIN_LIMIT or bool(TASK.search(bare)) or "$$" in bare
            or any(HEADING.match(x) for x in lines) or any(_table_at(lines, i) for i in range(len(lines))))


# ---------------- rich messages ----------------
def to_rich(text: str) -> str:
    """Claude's Markdown made safe for Telegram's rich Markdown."""
    def clean(s: str) -> str:
        s = IMAGE.sub(r"[\1](\2)", s)             # never make Telegram fetch a picture from a link
        s = s.replace("<", "&lt;")                # no HTML
        return re.sub(r"(?<![\\$])\$(?=\d)", r"\\$", s)  # "$5 ... $10" is money, not a formula

    text = _outside_code(text.strip(), clean)
    # A single line break would be joined into one line, so separate plain lines become paragraphs.
    out: list[str] = []
    fenced = False
    lines = text.split("\n")
    for i, line in enumerate(lines):
        is_fence = line.lstrip().startswith("```")
        if out and out[-1].strip() and line.strip() and not fenced:
            prev = out[-1]
            both_table = "|" in prev and "|" in line
            both_list = bool(LIST_ITEM.match(line)) and (bool(LIST_ITEM.match(prev)) or prev.startswith((" ", "\t")))
            both_quote = prev.lstrip().startswith(">") and line.lstrip().startswith(">")
            if both_quote:
                out.append(">")
            elif not (both_table or both_list or line.startswith(("  ", "\t"))):
                out.append("")
        out.append(line)
        if is_fence:
            fenced = not fenced
    return "\n".join(out)


# ---------------- normal messages (HTML) ----------------
def _inline(text: str) -> str:
    """Inline Markdown -> Telegram HTML."""
    kept: list[str] = []

    def keep(s: str) -> str:
        kept.append(s)
        return f"\x00{len(kept) - 1}\x00"

    text = text.replace("\x00", "")
    text = INLINE_CODE.sub(lambda m: keep(f"<code>{html.escape(m.group(2).strip(), quote=False)}</code>"), text)
    text = IMAGE.sub(r"[\1](\2)", text)
    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|~>$])", lambda m: keep(html.escape(m.group(1), quote=False)), text)
    text = re.sub(r"\[([^\]\n]+)\]\(((?:https?|tg|mailto):[^)\s]+)\)",
                  lambda m: keep(f'<a href="{html.escape(m.group(2))}">') + m.group(1) + keep("</a>"), text)
    text = re.sub(r"https?://\S+", lambda m: keep(html.escape(m.group(0), quote=False)), text)
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"<b>\1</b>", text)
    text = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", text)
    text = re.sub(r"\|\|(?=\S)(.+?)(?<=\S)\|\|", r"<tg-spoiler>\1</tg-spoiler>", text)
    text = re.sub(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"(?<![\w_])_(?=[^\s_])([^_\n]+?)(?<=[^\s_])_(?![\w_])", r"<i>\1</i>", text)
    while "\x00" in text:
        text = re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], text)
    return text


def _cells(row: str) -> list[str]:
    row = row.strip().removeprefix("|").removesuffix("|")
    return [re.sub(r"[*_`]{1,2}(\S(?:.*?\S)?)[*_`]{1,2}", r"\1", c.replace("\\|", "|").strip())
            for c in re.split(r"(?<!\\)\|", row)]


def _table_text(rows: list[str]) -> str:
    """A table as aligned monospace text (only used when a rich message was refused)."""
    data = [_cells(r) for r in rows]
    width = max(len(r) for r in data)
    data = [r + [""] * (width - len(r)) for r in data]
    w = [max(len(r[c]) for r in data) for c in range(width)]
    lines = [" | ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in data]
    lines.insert(1, "-+-".join("-" * x for x in w))
    return "<pre>" + html.escape("\n".join(lines), quote=False) + "</pre>"


def flat_tables(text: str, narrow: int = 32) -> str:
    """Tables for messages that can't have real ones: a small table as aligned text, a wide one as a list
    ("**first cell**" and then "column: value" lines), because wide aligned text breaks on a phone."""
    out: list[str] = []
    fenced = False
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("```"):
            fenced = not fenced
        if fenced or not _table_at(lines, i):
            out.append(lines[i])
            i += 1
            continue
        j = i + 2
        while j < len(lines) and "|" in lines[j]:
            j += 1
        head, rows = _cells(lines[i]), [_cells(x) for x in lines[i + 2:j]]
        cols = max(len(r) for r in [head, *rows])
        head, rows = head + [""] * (cols - len(head)), [r + [""] * (cols - len(r)) for r in rows]
        widths = [max(len(r[c]) for r in [head, *rows]) for c in range(cols)]
        if sum(widths) + 3 * (cols - 1) <= narrow:
            def draw(r: list[str]) -> str:
                return " | ".join(c.ljust(widths[k]) for k, c in enumerate(r)).rstrip()
            out += ["```", draw(head), "-+-".join("-" * w for w in widths), *map(draw, rows), "```"]
        elif cols == 2:
            out += [f"- **{r[0]}**: {r[1]}" if r[0] else f"- {r[1]}" for r in rows]
        else:
            for r in rows:
                if out and out[-1].strip():
                    out.append("")
                out.append(f"**{r[0] or '-'}**")
                out += [f"- {head[k]}: {r[k]}" if head[k] else f"- {r[k]}" for k in range(1, cols) if r[k]]
            out.append("")
        i = j
    return "\n".join(out).strip("\n")


def to_html(text: str) -> str:
    out: list[str] = []
    pos = 0
    text = text.strip()
    for m in FENCE.finditer(text):
        out.append(_lines_html(text[pos:m.start()].strip("\n")))
        cls = f' class="language-{html.escape(m.group(1))}"' if m.group(1) else ""
        out.append(f"<pre><code{cls}>{html.escape(m.group(2), quote=False)}</code></pre>")
        pos = m.end()
    out.append(_lines_html(text[pos:].strip("\n")))
    return "\n".join(x for x in out if x)


def _lines_html(text: str) -> str:
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        if _table_at(lines, i):
            j = i + 2
            while j < len(lines) and "|" in lines[j]:
                j += 1
            out.append(_table_text([line, *lines[i + 2:j]]))
            i = j
            continue
        if line.lstrip().startswith(">"):
            j = i
            while j < len(lines) and lines[j].lstrip().startswith(">"):
                j += 1
            quote = "\n".join(_inline(re.sub(r"^[ \t]*> ?", "", x)) for x in lines[i:j])
            out.append(f"<blockquote>{quote}</blockquote>")
            i = j
            continue
        if h := HEADING.match(line):
            out.append(f"<b>{re.sub('</?b>', '', _inline(h.group(2)))}</b>")
        elif re.match(r"^[ \t]*(-{3,}|\*{3,}|_{3,})[ \t]*$", line):
            out.append("")
        elif b := re.match(r"^([ \t]*)[-*+][ \t]+(.*)$", line):
            out.append(b.group(1) + "• " + _inline(b.group(2)))
        else:
            out.append(_inline(line))
        i += 1
    return "\n".join(out)


def split(text: str, limit: int = PLAIN_LIMIT) -> list[str]:
    """Cut Markdown into pieces at line breaks; a code block that is cut is closed and reopened."""
    parts: list[str] = []
    cur, size, fence = [], 0, ""
    for line in text.split("\n"):
        for piece in [line[i:i + limit] for i in range(0, len(line), limit)] or [""]:
            if size + len(piece) + 1 > limit and cur:
                parts.append("\n".join(cur + (["```"] if fence else [])))
                cur, size = ([fence], len(fence) + 1) if fence else ([], 0)
            cur.append(piece)
            size += len(piece) + 1
            if piece.lstrip().startswith("```"):
                fence = "" if fence else piece.strip()
    parts.append("\n".join(cur))
    return [p for p in parts if p.strip()] or ["…"]
