"""The agent's output contract (D8.6), and how findings map onto a GitHub review."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from importlib import resources

import jsonschema
from markdown_it import MarkdownIt

from tanuki.diffmap import DiffFile

SEVERITIES = ("critical", "important", "suggestion")
_RANK = {s: i for i, s in enumerate(SEVERITIES)}
_RULE_HEADING = re.compile(r"^## ([a-z][a-z0-9-]*\.[a-z0-9][a-z0-9-]*) \(", re.M)
_MD = MarkdownIt("commonmark")


class FindingsError(ValueError):
    pass


@dataclass(frozen=True)
class Finding:
    severity: str
    rule: str
    path: str
    line: int
    start_line: int | None
    body: str
    suggestion: str | None
    fix: str = ""


@dataclass(frozen=True)
class Findings:
    summary: str
    findings: list[Finding]
    follow_ups: list[str]
    not_checked: list[str]


@dataclass(frozen=True)
class ReviewPlan:
    inline: list[Finding]
    outside: list[Finding]
    summary: str
    follow_ups: list[str]
    not_checked: list[str]


def load_schema() -> dict:
    text = resources.files("tanuki").joinpath("schema/findings.schema.json").read_text()
    return json.loads(text)


_VALIDATOR = jsonschema.Draft202012Validator(load_schema())


def parse_findings(data: dict) -> Findings:
    errors = sorted(_VALIDATOR.iter_errors(data), key=lambda e: list(e.path))
    if errors:
        e = errors[0]
        where = "/".join(str(p) for p in e.path) or "(top level)"
        raise FindingsError(f"{where}: {e.message}")
    return Findings(
        summary=data["summary"],
        findings=[Finding(**x) for x in data["findings"]],
        follow_ups=list(data["follow_ups"]),
        not_checked=list(data["not_checked"]),
    )


def rule_ids(reviewing_md: str) -> set[str]:
    """Rule IDs from headings of the form `## <area>.<id> (`."""
    return set(_RULE_HEADING.findall(reviewing_md))


def rule_anchors(reviewing_md: str) -> dict[str, str]:
    """Rule ID -> the anchor GitHub gives its heading (github-slugger, repeats numbered)."""
    tokens = _MD.parse(reviewing_md)
    seen: dict[str, int] = {}
    anchors: dict[str, str] = {}
    for opening, inline in zip(tokens, tokens[1:]):
        if opening.type != "heading_open":
            continue
        text = "".join(c.content for c in inline.children or [] if c.type in ("text", "code_inline"))
        base = slug = "".join(c for c in text.lower() if c.isalnum() or c in " -_").replace(" ", "-")
        while slug in seen:
            seen[base] += 1
            slug = f"{base}-{seen[base]}"
        seen[slug] = 0
        m = _RULE_HEADING.match(f"## {inline.content}") if opening.tag == "h2" else None
        if m and m.group(1) not in anchors:
            anchors[m.group(1)] = slug
    return anchors


def _normalize_path(path: str) -> str:
    for prefix in ("/src/", "./"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def _inline_ok(x: Finding, diff: dict[str, DiffFile]) -> bool:
    f = diff.get(x.path)
    if f is None:
        return False
    hunk = f.hunk_index(x.line)
    if hunk is None:
        return False
    return x.start_line is None or (x.start_line < x.line and f.hunk_index(x.start_line) == hunk)


def _range_start(x: Finding) -> int | None:
    """None for a single line (start_line == line) or a whole file (line 0); else start_line.

    A start after the line is kept, so the finding goes to the body."""
    if x.line < 1 or x.start_line is None or x.start_line < 1 or x.start_line == x.line:
        return None
    return x.start_line


def _merge(findings: list[Finding]) -> list[Finding]:
    merged: dict[tuple[str, int], Finding] = {}
    for x in findings:
        key = (x.path, x.line)
        prev = merged.get(key)
        if prev is None:
            merged[key] = x
            continue
        severity = min(prev.severity, x.severity, key=_RANK.__getitem__)
        # The range and the suggestion belong together: take both from one finding.
        source = prev if prev.suggestion is not None or x.suggestion is None else x
        merged[key] = replace(
            prev,
            severity=severity,
            body=f"{prev.body}\n\n{x.body}",
            fix="\n\n".join(t for t in (prev.fix, x.fix) if t.strip()),
            start_line=source.start_line,
            suggestion=source.suggestion,
        )
    return list(merged.values())


def plan_review(f: Findings, diff: dict[str, DiffFile], known_rules: set[str],
                max_inline: int) -> ReviewPlan:
    cleaned = [
        replace(x, path=_normalize_path(x.path),
                rule=x.rule if x.rule in known_rules else "other",
                start_line=_range_start(x))
        for x in f.findings
    ]
    ordered = sorted(_merge(cleaned), key=lambda x: (_RANK[x.severity], x.path, x.line))
    inline: list[Finding] = []
    outside: list[Finding] = []
    for x in ordered:
        if _inline_ok(x, diff) and len(inline) < max_inline:
            inline.append(x)
        else:
            outside.append(replace(x, suggestion=None))
    return ReviewPlan(inline, outside, f.summary, list(f.follow_ups), list(f.not_checked))
