"""Turn a review plan into the GitHub review payload, and the fixed reply texts."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from urllib.parse import quote

from markdown_it import MarkdownIt

from tanuki.findings import Finding, ReviewPlan
from tanuki.sanitize import neutralize

MAX_BODY = 60000
# Per-item character caps for model-written text, tried in order until the body fits.
_CAPS = (4000, 1000, 250, 60)
_MAX_LIST_ITEMS = 50
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_MD = MarkdownIt("commonmark").enable("table")

REPLIES = {
    "in_progress": "A Tanuki review of this PR is already queued or running; ask again after it is posted.",
    "budget": "Tanuki reviews are paused because this month's budget is used up; they resume on the 1st (UTC).",
    "not_maintainer": "Only Ginkgo maintainers can request Tanuki reviews.",
    "not_open_pr": "Tanuki reviews open pull requests only.",
    "missed": "Tanuki was offline when this was posted and missed it; please post the command again.",
}


@dataclass(frozen=True)
class ReviewMeta:
    job_id: int
    repo: str
    head_sha: str
    requester: str
    model: str
    rules_ref: str
    rules_sha: str
    message: str
    message_truncated: bool
    rules_fallback: bool
    tanuki_url: str
    comment_id: int


@dataclass(frozen=True)
class ReviewPayload:
    body: str
    comments: list[dict]


def marker(job_id: int, comment_id: int) -> str:
    """Last line of every review; the command's comment ID keeps it unique across databases."""
    return f"<!-- tanuki-job: {job_id} comment: {comment_id} -->"


def failure_reply(reason: str, job_id: int) -> str:
    return f"Tanuki could not finish this review ({reason}; job {job_id}). Please ask again."


def help_text(bot_login: str, model: str, queue_length: int, tanuki_url: str) -> str:
    return (
        "Tanuki commands:\n"
        f'- `@{bot_login} review "<message>"`: review this pull request; the optional '
        "message says what to focus on.\n"
        f"- `@{bot_login} help`: show this help.\n\n"
        f"Only maintainers can use them. Model: {model}. Reviews waiting: {queue_length}.\n\n"
        f"How it works: {tanuki_url}"
    )


def _seal(md: str) -> str:
    """Close a fence left open at the end, so nothing appended after it becomes code."""
    for _ in range(3):
        probe = md + "\n\nzz"
        last = probe.count("\n")
        still_open = [
            t for t in _MD.parse(probe)
            if t.type == "fence" and t.map and t.map[0] <= last < t.map[1]
        ]
        if not still_open:
            return md
        md += "\n" + still_open[-1].markup
    return md


def _header(meta: ReviewMeta) -> str:
    if not meta.requester:
        who = "requested from the command line"
    elif _LOGIN.fullmatch(meta.requester):
        who = f"requested by @{meta.requester}"
    else:
        who = "requested by an unrecognized account"
    line = (f"**Tanuki review** of {meta.head_sha[:7]} · {who} · {meta.model} · "
            f"rules from {meta.rules_ref}@{meta.rules_sha[:7]}")
    if meta.rules_fallback:
        line += " (the target branch has no review rules)"
    return line


def _footer(meta: ReviewMeta) -> str:
    return ("<sub>Automated review by Tanuki; it can be wrong, so check each finding before "
            f"acting on it. How it works: {meta.tanuki_url}</sub>\n\n{marker(meta.job_id, meta.comment_id)}")


def _count_line(n_total: int, by_severity: dict[str, int], n_inline: int) -> str:
    if n_total == 0:
        return "No findings."
    noun = "finding" if n_total == 1 else "findings"
    verb = "is" if n_inline == 1 else "are"
    return (f"{n_total} {noun} ({by_severity['critical']} critical, "
            f"{by_severity['important']} important, {by_severity['suggestion']} suggestion); "
            f"{n_inline} {verb} inline below.")


def _permalink(meta: ReviewMeta, x: Finding) -> str:
    if x.line < 1:
        anchor = ""
    elif x.start_line is not None and x.start_line < x.line:
        anchor = f"#L{x.start_line}-L{x.line}"
    else:
        anchor = f"#L{x.line}"
    return f"https://github.com/{meta.repo}/blob/{meta.head_sha}/{quote(x.path, safe='/')}{anchor}"


def _outside_item(meta: ReviewMeta, x: Finding, cap: int) -> str:
    shown = re.sub(r"[\[\]`\n]", "", x.path)
    where = shown if x.line < 1 else f"{shown}:{x.line}"
    lines = [f"- {x.severity}: [{where}]({_permalink(meta, x)}) [{x.rule}]"]
    for body_line in x.body[:cap].replace("\r\n", "\n").split("\n"):
        lines.append(f"  {body_line}" if body_line.strip() else "")
    return "\n".join(lines)


def _bullets(title: str, items: list[str], cap: int) -> str | None:
    if not items:
        return None
    kept = [" ".join(i[: max(cap // 4, 40)].split()) for i in items[:_MAX_LIST_ITEMS]]
    return title + "\n" + "\n".join(f"- {i}" for i in kept)


def _body(plan: ReviewPlan, meta: ReviewMeta, prefixes: Sequence[str]) -> str:
    all_findings = plan.inline + plan.outside
    counts = {s: sum(1 for x in all_findings if x.severity == s)
              for s in ("critical", "important", "suggestion")}
    allowed = (*prefixes, f"https://github.com/{meta.repo}/blob/{meta.head_sha}/")
    head = _header(meta)
    foot = _footer(meta)

    def build(cap: int, keep: int) -> str:
        parts = []
        if meta.message:
            parts.append(f"Focus: {meta.message}" + (" (shortened)" if meta.message_truncated else ""))
        parts.append(_count_line(len(all_findings), counts, len(plan.inline)))
        if plan.summary.strip():
            parts.append(plan.summary[:cap])
        if plan.outside:
            items = [_outside_item(meta, x, cap) for x in plan.outside[:keep]]
            if keep < len(plan.outside):
                items.append(f"- … {len(plan.outside) - keep} more findings omitted (size limit).")
            parts.append("Findings outside the diff:\n\n" + "\n".join(items))
        for title, items in (("Follow-ups:", plan.follow_ups), ("Not checked:", plan.not_checked)):
            block = _bullets(title, items, cap)
            if block:
                parts.append(block)
        agent = _seal(neutralize("\n\n".join(parts), allowed))
        return f"{head}\n\n{agent}\n\n{foot}"

    n = len(plan.outside)
    for cap in _CAPS:
        if len(build(cap, 0)) > MAX_BODY:
            continue
        lo, hi = 0, n
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(build(cap, mid)) <= MAX_BODY:
                lo = mid
            else:
                hi = mid - 1
        return build(cap, lo)
    return f"{head}\n\nThe review text was too long to post.\n\n{foot}"


def _suggestion_block(s: str) -> str:
    s = s.replace("\r\n", "\n")
    longest = max((len(run) for run in re.findall(r"`+", s)), default=0)
    fence = "`" * max(3, longest + 1)
    if s and not s.endswith("\n"):
        s += "\n"
    return f"{fence}suggestion\n{s}{fence}"


def _comment(x: Finding, prefixes: Sequence[str]) -> dict:
    head = f"**{x.severity}** [{x.rule}]"
    text = head
    for cap in _CAPS:
        body = _seal(neutralize(x.body[:cap], prefixes))
        text = f"{head}\n{body}"
        if x.suggestion is not None:
            with_suggestion = f"{text}\n\n{_suggestion_block(x.suggestion)}"
            if len(with_suggestion) <= MAX_BODY:
                text = with_suggestion
                break
            text += "\n\n(The suggested change was too long to post.)"
        if len(text) <= MAX_BODY:
            break
    c = {"path": x.path, "line": x.line, "side": "RIGHT", "body": text[:MAX_BODY]}
    if x.start_line is not None:
        c["start_line"] = x.start_line
        c["start_side"] = "RIGHT"
    return c


def render_review(plan: ReviewPlan, meta: ReviewMeta,
                  allowed_link_prefixes: Sequence[str]) -> ReviewPayload:
    return ReviewPayload(
        body=_body(plan, meta, allowed_link_prefixes),
        comments=[_comment(x, allowed_link_prefixes) for x in plan.inline],
    )


def render_all_in_body(plan: ReviewPlan, meta: ReviewMeta,
                       allowed_link_prefixes: Sequence[str]) -> ReviewPayload:
    """Fallback when GitHub rejects the inline comments: everything goes in the body."""
    moved = [replace(x, suggestion=None) for x in plan.inline]
    flat = replace(plan, inline=[], outside=moved + plan.outside)
    return ReviewPayload(body=_body(flat, meta, allowed_link_prefixes), comments=[])
