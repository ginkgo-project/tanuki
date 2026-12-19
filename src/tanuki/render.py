"""Turn a review plan into the GitHub review payload, and the fixed reply texts."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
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
_SEVERITY = {"critical": ("🔴", "Critical"), "important": ("🟠", "Important"), "suggestion": ("🔵", "Suggestion")}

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
    rules_path: str
    rule_anchors: Mapping[str, str]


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
    return f"**Tanuki review** of {meta.head_sha[:7]} · {who}"


def _footer(meta: ReviewMeta) -> str:
    rules = f"rules from {html.escape(meta.rules_ref)}@{meta.rules_sha[:7]}"
    if meta.rules_fallback:
        rules += " (the target branch has no review rules)"
    return (f"<sub>{html.escape(meta.model)} · {rules} · Automated review by Tanuki; it can be wrong, so check "
            f"each finding before acting on it. How it works: {meta.tanuki_url}</sub>\n\n"
            f"{marker(meta.job_id, meta.comment_id)}")


def _count_line(n_total: int, by_severity: dict[str, int], n_inline: int) -> str:
    if n_total == 0:
        return "No findings."
    noun = "finding" if n_total == 1 else "findings"
    verb = "is" if n_inline == 1 else "are"
    counts = [f"{_SEVERITY[s][0]} {n} {s}{'s' if s == 'suggestion' and n > 1 else ''}"
              for s, n in by_severity.items() if n]
    return f"{n_total} {noun}: {' · '.join(counts)}; {n_inline} {verb} inline below."


def _severity(x: Finding) -> str:
    emoji, label = _SEVERITY[x.severity]
    return f"{emoji} **{label}**"


def _rules_url(meta: ReviewMeta) -> str:
    return f"https://github.com/{meta.repo}/blob/{meta.rules_sha}/{quote(meta.rules_path, safe='/')}"


def _rule(meta: ReviewMeta, rule: str) -> str:
    """The rule ID, linked to its heading in the rules file when it has one."""
    anchor = meta.rule_anchors.get(rule)
    return f"[`{rule}`]({_rules_url(meta)}#{anchor})" if anchor else f"`{rule}`"


def _indent(text: str) -> list[str]:
    return [f"  {line}" if line.strip() else "" for line in text.replace("\r\n", "\n").split("\n")]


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
    lines = [f"- {_severity(x)} · [{where}]({_permalink(meta, x)}) · {_rule(meta, x.rule)}", *_indent(x.body[:cap])]
    if x.fix.strip():
        lines += ["", *_indent(f"**Fix:** {x.fix[:cap]}")]
    return "\n".join(lines)


def _bullets(items: list[str], cap: int) -> list[str]:
    return [f"- {' '.join(i[: max(cap // 4, 40)].split())}" for i in items[:_MAX_LIST_ITEMS]]


def _body(plan: ReviewPlan, meta: ReviewMeta, prefixes: Sequence[str]) -> str:
    all_findings = plan.inline + plan.outside
    counts = {s: sum(1 for x in all_findings if x.severity == s)
              for s in ("critical", "important", "suggestion")}
    allowed = (*prefixes, f"https://github.com/{meta.repo}/blob/{meta.head_sha}/", f"{_rules_url(meta)}#")
    head = _header(meta)
    foot = _footer(meta)

    def build(cap: int, keep: int) -> str:
        parts = []
        if meta.message:
            parts.append(f"**Focus:** {meta.message}" + (" (shortened)" if meta.message_truncated else ""))
        parts.append(_count_line(len(all_findings), counts, len(plan.inline)))
        if plan.summary.strip():
            parts.append(plan.summary[:cap])
        if plan.outside:
            items = [_outside_item(meta, x, cap) for x in plan.outside[:keep]]
            if keep < len(plan.outside):
                items.append(f"- … {len(plan.outside) - keep} more findings omitted (size limit).")
            parts.append("**Findings outside the diff**\n\n" + "\n".join(items))
        if plan.follow_ups:
            parts.append("\n".join(["**Follow-ups**", *_bullets(plan.follow_ups, cap)]))
        blocks = [head, _seal(neutralize("\n\n".join(parts), allowed))]
        if plan.not_checked:
            # The raw HTML is ours; the items are neutralized, so they cannot close it.
            items = _bullets(plan.not_checked, cap)
            inner = _seal(neutralize("\n".join(items), allowed))
            blocks.append(f"<details>\n<summary>Not checked ({len(items)})</summary>\n\n{inner}\n\n</details>")
        return "\n\n".join([*blocks, foot])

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


def _comment(x: Finding, meta: ReviewMeta, prefixes: Sequence[str]) -> dict:
    head = f"{_severity(x)} · {_rule(meta, x.rule)}"
    text = head
    for cap in _CAPS:
        text = f"{head}\n\n{_seal(neutralize(x.body[:cap], prefixes))}"
        if x.fix.strip():
            # Labelled before neutralizing, so a fence opened in the fix is closed here.
            text += "\n\n" + _seal(neutralize(f"**Fix:** {x.fix[:cap]}", prefixes))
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
        comments=[_comment(x, meta, allowed_link_prefixes) for x in plan.inline],
    )


def render_all_in_body(plan: ReviewPlan, meta: ReviewMeta,
                       allowed_link_prefixes: Sequence[str]) -> ReviewPayload:
    """Fallback when GitHub rejects the inline comments: everything goes in the body."""
    moved = [replace(x, suggestion=None) for x in plan.inline]
    flat = replace(plan, inline=[], outside=moved + plan.outside)
    return ReviewPayload(body=_body(flat, meta, allowed_link_prefixes), comments=[])
