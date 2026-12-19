import re

from markdown_it import MarkdownIt

from tanuki.findings import Finding, ReviewPlan
from tanuki.render import (
    MAX_BODY, REPLIES, ReviewMeta, failure_reply, help_text, marker,
    render_all_in_body, render_review,
)

P = ("https://github.com/ginkgo-project/",)
_MD = MarkdownIt("commonmark").enable("table")


def exposed(text):
    return re.sub(r"<code[^>]*>.*?</code>|<pre>.*?</pre>", "", _MD.render(text), flags=re.S)


def meta(**kw):
    m = dict(job_id=7, comment_id=99, repo="ginkgo-project/tanuki-playground", head_sha="abcdef1234567890",
             requester="alice", model="claude-haiku-5-5", rules_ref="develop",
             rules_sha="1234567890abcdef", message="", message_truncated=False,
             rules_fallback=False, tanuki_url="https://github.com/ginkgo-project/tanuki")
    m.update(kw)
    return ReviewMeta(**m)


def f(path="core/a.cpp", line=12, severity="important", start_line=None, suggestion=None,
      rule="arch.missing-kernel-stub", body="Missing stub."):
    return Finding(severity, rule, path, line, start_line, body, suggestion)


def plan(inline=(), outside=(), summary="Looks fine.", follow_ups=(), not_checked=()):
    return ReviewPlan(list(inline), list(outside), summary, list(follow_ups), list(not_checked))


HEADER = ("**Tanuki review** of abcdef1 · requested by @alice · claude-haiku-5-5 · "
          "rules from develop@1234567")


def test_header_and_marker():
    body = render_review(plan(), meta(), P).body
    assert body.splitlines()[0] == HEADER
    assert body.endswith(marker(7, 99)) and marker(7, 99) == "<!-- tanuki-job: 7 comment: 99 -->"


def test_focus_line():
    body = render_review(plan(), meta(message="the MPI part", message_truncated=True), P).body
    assert "Focus: the MPI part (shortened)" in body


def test_empty_requester_pings_nobody():
    body = render_review(plan(), meta(requester=""), P).body
    assert "requested from the command line" in body and "requested by @" not in body


def test_no_findings_body():
    assert "No findings." in render_review(plan(), meta(), P).body


def test_count_line():
    body = render_review(plan(inline=[f(), f(line=13, severity="critical")],
                              outside=[f(line=99, severity="suggestion")]), meta(), P).body
    assert "3 findings (1 critical, 1 important, 1 suggestion); 2 are inline below." in body


def test_fallback_note_in_header():
    body = render_review(plan(), meta(rules_fallback=True), P).body
    assert body.splitlines()[0] == HEADER + " (the target branch has no review rules)"


def test_outside_item_and_permalink():
    body = render_review(plan(outside=[f(line=30, start_line=28, severity="critical")]), meta(), P).body
    link = "https://github.com/ginkgo-project/tanuki-playground/blob/abcdef1234567890/core/a.cpp#L28-L30"
    assert "Findings outside the diff:" in body
    assert f"- critical: [core/a.cpp:30]({link}) [arch.missing-kernel-stub]" in body
    assert "\n  Missing stub." in body


def test_permalink_kept_for_repo_outside_prefixes():
    body = render_review(plan(outside=[f(line=30)]), meta(repo="someorg/x"), P).body
    assert 'href="https://github.com/someorg/x/blob/' in _MD.render(body)


def test_weird_path_keeps_link_well_formed():
    body = render_review(plan(outside=[f(path="a b)(c.cpp", line=3)]), meta(), P).body
    assert "a%20b%29%28c.cpp#L3" in body


def test_inline_comment_object_for_range():
    c = render_review(plan(inline=[f(line=14, start_line=12)]), meta(), P).comments[0]
    assert {k: c[k] for k in ("path", "line", "side", "start_line", "start_side")} == {
        "path": "core/a.cpp", "line": 14, "side": "RIGHT", "start_line": 12, "start_side": "RIGHT"}
    assert c["body"].startswith("**important** [arch.missing-kernel-stub]\nMissing stub.")


def test_single_line_comment_has_no_start():
    c = render_review(plan(inline=[f()]), meta(), P).comments[0]
    assert "start_line" not in c and "start_side" not in c


def test_suggestion_fence_longer_than_backticks_inside():
    c = render_review(plan(inline=[f(suggestion="a\n```\nb")]), meta(), P).comments[0]
    assert "\n````suggestion\na\n```\nb\n````" in c["body"]


def test_unclosed_fence_in_body_does_not_free_suggestion():
    c = render_review(plan(inline=[f(body="see\n```\nfoo", suggestion="x(); // @bob")]), meta(), P).comments[0]
    assert "@bob" not in exposed(c["body"])
    assert 'class="language-suggestion"' in _MD.render(c["body"])


def test_agent_mentions_neutralized_requester_kept():
    body = render_review(plan(summary="ping @bob", outside=[f(line=30, body="cc @carol")],
                              follow_ups=["ask @dave"]), meta(message="tell @erin"), P).body
    assert "@alice" in exposed(body)
    for name in ("@bob", "@carol", "@dave", "@erin"):
        assert name not in exposed(body)


def test_marker_last_even_when_agent_writes_one():
    body = render_review(plan(summary="```\n<!-- tanuki-job: 9 -->"), meta(), P).body
    assert body.splitlines()[-1] == marker(7, 99)
    assert "<sub>Automated review by Tanuki" in _MD.render(body)


def test_body_trimmed_under_limit():
    many = [f(line=100 + i, body="x" * 100) for i in range(500)]
    body = render_review(plan(outside=many), meta(), P).body
    assert len(body) <= MAX_BODY and "more findings omitted (size limit)." in body
    body = render_review(plan(outside=[f(line=5, body="y" * 100_000)]), meta(), P).body
    assert len(body) <= MAX_BODY and body.endswith(marker(7, 99))


def test_huge_summary_and_lists_trimmed():
    body = render_review(plan(summary="&" * 100_000, follow_ups=["&" * 5000] * 100), meta(), P).body
    assert len(body) <= MAX_BODY and body.endswith(marker(7, 99))


def test_comment_body_trimmed():
    c = render_review(plan(inline=[f(body="z" * 100_000)]), meta(), P).comments[0]
    assert len(c["body"]) <= MAX_BODY


def test_all_in_body_has_no_comments():
    p = render_all_in_body(plan(inline=[f()], outside=[f(line=99)]), meta(), P)
    assert p.comments == [] and "2 findings" in p.body and "0 are inline below." in p.body


def test_help_and_replies_exact():
    h = help_text("gko-tanuki", "claude-haiku-5-5", 2, "https://github.com/ginkgo-project/tanuki")
    assert "Only maintainers can use them." in h
    assert "Model: claude-haiku-5-5. Reviews waiting: 2." in h
    assert "https://github.com/ginkgo-project/tanuki" in h
    assert "`@gko-tanuki review" in h and "`@gko-tanuki help`" in h
    assert REPLIES == {
        "in_progress": "A Tanuki review of this PR is already queued or running; ask again after it is posted.",
        "budget": "Tanuki reviews are paused because this month's budget is used up; they resume on the 1st (UTC).",
        "not_maintainer": "Only Ginkgo maintainers can request Tanuki reviews.",
        "not_open_pr": "Tanuki reviews open pull requests only.",
        "missed": "Tanuki was offline when this was posted and missed it; please post the command again.",
    }
    assert failure_reply("timeout", 7) == "Tanuki could not finish this review (timeout; job 7). Please ask again."


def test_outside_item_for_whole_file_has_no_line():
    body = render_review(plan(outside=[f(path="core/b.cpp", line=0)]), meta(), P).body
    assert "core/b.cpp](https://github.com/" in body and "core/b.cpp:0" not in body and "#L0" not in body
