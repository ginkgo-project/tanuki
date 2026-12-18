"""Parse `@<bot> <command> [message]` out of a GitHub comment."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_QUOTES = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"))
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_QUOTE_LINE = re.compile(r"^ {0,3}>")


@dataclass(frozen=True)
class Command:
    name: Literal["review", "help", "unknown"]
    message: str
    truncated: bool


def _strip_quotes(text: str) -> str:
    for open_q, close_q in _QUOTES:
        if len(text) >= 2 and text.startswith(open_q) and text.endswith(close_q):
            return text[len(open_q):-len(close_q)].strip()
    return text


def parse_command(body: str, bot_login: str, max_message_chars: int) -> Command | None:
    """Return the first command line's command, or None if there is none.

    A command line starts with @bot_login (at most three spaces of indent),
    outside fenced code blocks and blockquotes.
    """
    mention = re.compile(r"^ {0,3}@" + re.escape(bot_login) + r"(?![\w-])", re.I)
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    fence: str | None = None
    for i, line in enumerate(lines):
        f = _FENCE.match(line)
        if fence is not None:
            if f and f.group(1)[0] == fence[0] and len(f.group(1)) >= len(fence):
                fence = None
            continue
        if f:
            fence = f.group(1)
            continue
        if _QUOTE_LINE.match(line):
            continue
        m = mention.match(line)
        if not m:
            continue
        rest = line[m.end():].strip()
        parts = rest.split(None, 1)
        if not parts:
            return Command("unknown", "", False)
        word, first = parts[0], (parts[1] if len(parts) > 1 else "")
        name = word.lower()
        if name not in ("review", "help"):
            return Command("unknown", "", False)
        message = "\n".join([first.strip(), *lines[i + 1:]]).strip()
        message = _strip_quotes(message)
        truncated = len(message) > max_message_chars
        if truncated:
            message = message[:max_message_chars]
        return Command(name, message, truncated)
    return None
