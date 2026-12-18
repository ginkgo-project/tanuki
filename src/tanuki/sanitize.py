"""Make model-written Markdown safe to post: no mentions, outside links or raw HTML.

Code is left as written. Block code (fenced and indented) is found with a
CommonMark parser, so list and quote nesting match GitHub; inline code spans
are found per line, and anything that is not surely a code span is treated as
text, which is the safe direction.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from markdown_it import MarkdownIt

_MD = MarkdownIt("commonmark").enable("table")

_PUNCT = r"!-/:-@\[-`{-~"
_NAME = r"[A-Za-z0-9][A-Za-z0-9-]*(?:/[A-Za-z0-9][A-Za-z0-9_-]*)?"


def _dest(name: str) -> str:
    return rf"\s*<?(?P<{name}>[^\s()<>]*)>?"

_TITLE = r"""(?:\s+(?:"[^"\n]*"|'[^'\n]*'))?\s*\)"""

_TOKEN = re.compile(
    rf"(?P<image>!\[(?P<ialt>[^\[\]\n]*)\]\({_dest('iurl')}{_TITLE})"
    rf"|(?P<link>\[(?P<ltext>[^\[\]\n]*)\]\({_dest('lurl')}{_TITLE})"
    rf"|(?P<close>\]\({_dest('curl')})"
    rf"|(?P<refdef>\[[^\[\]\n]+\]:[ \t]*<?(?P<rurl>[^\s<>]*))"
    rf"|(?P<mention>(?<![A-Za-z0-9_])\\?@{_NAME})"
    r"|(?P<xref>(?<![A-Za-z0-9_./-])(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>[A-Za-z0-9._-]+)#\d+)"
    r"|(?P<url>https?://[^\s<>`\[\]()]+)"
    r"|(?P<www>(?<![A-Za-z0-9_./-])www\.[^\s<>`\[\]()]+)"
    rf"|(?P<esc>\\[{_PUNCT}])"
    r"|(?P<bs>\\)"
    r"|(?P<tick>`)"
    r"|(?P<amp>&)"
    r"|(?P<lt><)"
)
_TRAILING = ".,;:!?'\"*_~"


def _code(s: str) -> str:
    return f"`{s}`"


class _Neutralizer:
    def __init__(self, prefixes: Sequence[str]):
        self.prefixes = tuple(prefixes)

    def allowed(self, url: str) -> bool:
        return bool(url) and url.startswith(self.prefixes)

    def text(self, s: str) -> str:
        """Neutralize a piece of text that contains no code."""
        return _TOKEN.sub(self._token, s)

    def _token(self, m: re.Match) -> str:
        kind = m.lastgroup
        g = m.group
        if m.group("image") is not None:
            url = g("iurl")
            return f"![{self.text(g('ialt'))}]({url})" if self.allowed(url) else "[image removed]"
        if m.group("link") is not None:
            url = g("lurl")
            if self.allowed(url):
                return f"[{self.text(g('ltext'))}]({url})"
            return f"{self.text(g('ltext'))} ({_code(url)})" if url else self.text(g("ltext"))
        if m.group("close") is not None:
            # "](" that did not parse as a whole link above: keep only allowed targets.
            url = g("curl")
            return m.group(0) if self.allowed(url) else "]\\(" + self.text(m.group(0)[2:])
        if m.group("refdef") is not None:
            url = g("rurl")
            rest = m.group(0)[1:]
            return m.group(0) if self.allowed(url) else "\\[" + self.text(rest)
        if m.group("mention") is not None:
            return _code(m.group(0).lstrip("\\"))
        if m.group("xref") is not None:
            repo_url = f"https://github.com/{g('owner')}/{g('repo')}/"
            return m.group(0) if self.allowed(repo_url) else _code(m.group(0))
        if m.group("url") is not None or m.group("www") is not None:
            whole = m.group(0)
            url = whole.rstrip(_TRAILING)
            tail = whole[len(url):]
            return whole if self.allowed(url) else _code(url) + tail
        if kind == "esc":
            return m.group(0)
        if kind == "bs":
            return "\\\\"
        if kind == "tick":
            return "\\`"
        if kind == "amp":
            return "&amp;"
        if kind == "lt":
            return "&lt;"
        return m.group(0)

    def line(self, line: str, in_table: bool) -> str:
        """Neutralize one non-block-code line, keeping its inline code spans."""
        pieces: list[str] = []
        start = i = 0
        n = len(line)
        while i < n:
            c = line[i]
            if c == "\\" and i + 1 < n and re.match(rf"[{_PUNCT}]", line[i + 1]):
                i += 2
                continue
            if c != "`":
                i += 1
                continue
            j = i
            while j < n and line[j] == "`":
                j += 1
            run = j - i
            close = _closing_run(line, j, run)
            if close is not None:
                inner = line[j:close]
                if not (in_table and re.search(r"(?<!\\)\|", inner)):
                    pieces.append(self.text(line[start:i]))
                    pieces.append(line[i:close + run])
                    i = start = close + run
                    continue
            i = j
        pieces.append(self.text(line[start:]))
        out = ""
        for p in pieces:
            # Two adjacent backtick runs would merge into one delimiter.
            if out.endswith("`") and p.startswith("`"):
                out += " "
            out += p
        return out


def _closing_run(line: str, k: int, run: int) -> int | None:
    n = len(line)
    while k < n:
        if line[k] != "`":
            k += 1
            continue
        m = k
        while m < n and line[m] == "`":
            m += 1
        if m - k == run:
            return k
        k = m
    return None


def neutralize(text: str, allowed_link_prefixes: Sequence[str]) -> str:
    """Defuse mentions, cross-references, raw HTML and links outside the allowed prefixes."""
    text = re.sub(r"\r\n?", "\n", text).replace("\0", "\ufffd")
    lines = text.split("\n")
    code: set[int] = set()
    table: set[int] = set()
    for tok in _MD.parse(text):
        if tok.map is None:
            continue
        if tok.type in ("fence", "code_block"):
            code.update(range(*tok.map))
        elif tok.type == "table_open":
            table.update(range(*tok.map))
    nz = _Neutralizer(allowed_link_prefixes)
    return "\n".join(
        line if i in code else nz.line(line, i in table) for i, line in enumerate(lines)
    )
