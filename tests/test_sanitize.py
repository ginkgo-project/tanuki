import re

import pytest

from markdown_it import MarkdownIt

from tanuki.sanitize import neutralize

A = ("https://github.com/ginkgo-project/",)
_MD = MarkdownIt("commonmark").enable("table")


def n(t):
    return neutralize(t, A)


def exposed(text):
    """Rendered HTML of text with code removed: what mention and link filters see."""
    html = _MD.render(text)
    return re.sub(r"<code>.*?</code>|<pre>.*?</pre>", "", html, flags=re.S)


# Plan cases

def test_mention_wrapped():
    assert n("ask @alice and @ginkgo-project/core") == "ask `@alice` and `@ginkgo-project/core`"


def test_email_untouched():
    assert n("mail a@b.org") == "mail a@b.org"


def test_code_untouched():
    assert n("`@alice` and\n```\n@bob <x>\n```") == "`@alice` and\n```\n@bob <x>\n```"


def test_html_comment_marker_removed():
    assert "<!--" not in n("<!-- tanuki-job: 7 -->")


def test_allowed_link_kept():
    assert n("[x](https://github.com/ginkgo-project/ginkgo/pull/1)") == "[x](https://github.com/ginkgo-project/ginkgo/pull/1)"


def test_other_link_defused():
    assert n("[docs](https://evil.example/x)") == "docs (`https://evil.example/x`)"


def test_external_image_removed():
    assert n("![a](https://evil.example/p.png)") == "[image removed]"


def test_bare_url_defused():
    assert n("see https://evil.example/x") == "see `https://evil.example/x`"


# Bypass attempts: the check is on rendered output, not on the string

def test_unmatched_backtick_cannot_pair_with_wrap():
    assert "@alice" not in exposed(n("a ` b @alice c"))


def test_escaped_mention():
    assert "@alice" not in exposed(n("\\@alice"))


def test_backslash_before_bare_url_keeps_it_in_code():
    assert "<code>https://evil.example/x</code>" in _MD.render(n("\\https://evil.example/x"))


def test_entity_mention():
    assert "@alice" not in exposed(n("&#64;alice"))


def test_list_fence_then_text():
    assert "@alice" not in exposed(n("- ```\n  x\n  ```\n@alice"))


def test_list_fence_closed_by_list_end():
    assert "@alice" not in exposed(n("- ```\n  x\n@alice\n```\n"))


def test_fenced_code_in_list_untouched():
    text = "1. Use:\n   ```cpp\n   std::vector<int> v; // @alice\n   ```"
    assert n(text) == text


def test_table_pipe_splits_code_span():
    out = n("| a | b |\n|---|---|\n| `x | @alice` | y |")
    assert "@alice" not in exposed(out)


def test_wrap_after_code_span_is_not_merged():
    out = n("`x`@alice")
    assert "@alice" not in exposed(out) and "<code>x</code>" in _MD.render(out)


def test_nested_bracket_link_defused():
    assert 'href="//evil' not in _MD.render(n("[a [b] c](//evil.example)"))


def test_protocol_relative_link_defused():
    assert 'href="//evil' not in _MD.render(n("[x](//evil.example)"))


def test_refdef_in_blockquote_defused():
    assert "evil" not in " ".join(re.findall(r'href="([^"]*)"', _MD.render(n("> [x]: //evil.example\n\n[x]"))))


def test_refdef_destination_on_next_line_defused():
    assert "evil" not in " ".join(re.findall(r'href="([^"]*)"', _MD.render(n("[x]:\n//evil.example\n\n[x]"))))


def test_no_raw_html():
    html = _MD.render(n('<img src="https://evil.example/p.png"> <details>@alice</details>'))
    assert "<img" not in html and "<details" not in html and "@alice" not in exposed(n("<b>@alice</b>"))


def test_cross_repo_reference_defused():
    assert n("see other/repo#12") == "see `other/repo#12`"
    assert n("see ginkgo-project/ginkgo#12") == "see ginkgo-project/ginkgo#12"


def test_www_url_defused():
    assert n("see www.evil.example") == "see `www.evil.example`"


def test_trailing_punctuation_stays_outside():
    assert n("see https://evil.example/x.") == "see `https://evil.example/x`."


def test_allowed_bare_url_kept():
    assert n("see https://github.com/ginkgo-project/ginkgo/pull/1") == "see https://github.com/ginkgo-project/ginkgo/pull/1"


def test_lookalike_prefix_defused():
    assert n("[x](https://github.com/ginkgo-project.evil.example/)") == "x (`https://github.com/ginkgo-project.evil.example/`)"


def test_plain_cpp_prose_readable():
    assert n("use a < b && c") == "use a &lt; b &amp;&amp; c"


# Whole-repo review: block structure that changes when earlier lines are neutralized.

PAYLOAD = '@alice see [the fix](https://evil.example/x) <img src="https://evil.example/t.png"> https://evil.example/y'


def assert_inert(out):
    html = exposed(out)
    assert "@alice" not in html, (out, html)
    assert "evil.example" not in re.sub(r"<code>.*?</code>", "", html, flags=re.S), (out, html)
    assert "<img" not in html and "<script" not in html and "<!--" not in html, (out, html)


@pytest.mark.parametrize("text", [
    f"<!-- x -->\n    {PAYLOAD}",
    f"<?x ?>\n    {PAYLOAD}",
    f"<!X>\n    {PAYLOAD}",
    f"<script></script>\n    {PAYLOAD}",
    f"<pre></pre>\n    {PAYLOAD}",
    f"[foo]: /url\n    {PAYLOAD}",
    f"[foo]: https://github.com/ginkgo-project/x\n    {PAYLOAD}",
    f"<div>\n~~~\n</div>\n\n~~~\n{PAYLOAD}\n~~~",
    f"<div>\n```\n</div>\n\n```\n{PAYLOAD}\n```",
])
def test_reported_block_bypasses(text):
    assert_inert(n(text))


@pytest.mark.parametrize("text", [
    "_@alice_", "__@alice__", "*_@alice_*", "_user_@alice", "x_@alice",
])
def test_mentions_inside_emphasis_wrapped(text):
    assert "`@alice`" in n(text)


@pytest.mark.parametrize("url", [
    "HTTPS://evil.example/x", "Http://evil.example/x", "ftp://evil.example/x", "FTP://evil.example/x",
])
def test_bare_urls_any_case_and_ftp_defused(url):
    assert f"`{url}`" in n(f"see {url} now")


def test_www_inside_emphasis_defused():
    assert "`www.evil.example/`" in n("_www.evil.example/_")


def test_cross_repo_reference_inside_emphasis_defused():
    assert "`evil/repo#1`" in n("_evil/repo#1_")


@pytest.mark.parametrize("url", [
    "https://github.com/ginkgo-project/../evil/repo",
    "https://github.com/ginkgo-project/./../evil/repo",
    "https://github.com/ginkgo-project/%2e%2e/evil/repo",
    "https://github.com/ginkgo-project/%2E%2E/evil/repo",
    "https://github.com/ginkgo-project/..%2fevil/repo",
    "https://github.com/ginkgo-project\\..\\evil",
])
def test_dot_segments_escape_the_allowed_prefix(url):
    assert url not in exposed(n(f"[x]({url})")).replace("&amp;", "&")
    assert 'href="' + url not in exposed(n(f"see {url}"))
    out = n(f"see {url} and [x]({url})")
    assert f"]({url})" not in out and f"see {url} " not in out


def test_allowed_link_with_plain_path_kept():
    assert n("[x](https://github.com/ginkgo-project/ginkgo/pull/1)") == \
        "[x](https://github.com/ginkgo-project/ginkgo/pull/1)"


_PREFIXES = ["<!-- x -->", "<?x ?>", "<!X>", "<script></script>", "<pre></pre>", "<div>", "</div>",
             "[foo]: /url", "[foo]: https://github.com/ginkgo-project/x", "```", "~~~", "````", "> ", "- ",
             "1. ", "    ", "\t", "| a | b |\n|---|---|", "", "<!--", "-->", "`", "``"]


def test_fuzz_block_constructs_never_expose_payload():
    import itertools
    count = 0
    for a, b in itertools.product(_PREFIXES, repeat=2):
        for sep in ("\n", "\n\n"):
            for indent in ("", "    ", "> ", "- "):
                assert_inert(n(f"{a}{sep}{b}\n{indent}{PAYLOAD}\n{b}"))
                count += 1
    assert count > 4000


def test_gate_falls_back_to_one_code_block(monkeypatch):
    from tanuki import sanitize
    monkeypatch.setattr(sanitize._Neutralizer, "line", lambda self, line, in_table: line)
    out = sanitize.neutralize(f"intro\n{PAYLOAD}\n```` x", A)
    assert_inert(out)
    assert PAYLOAD in out and out.startswith("`````")


def test_indented_code_is_neutralized_like_text():
    # markdown-it calls the second line code, GitHub continues the paragraph: neither may matter.
    out = n(f"[foo]: https://github.com/ginkgo-project/x\n    {PAYLOAD}")
    assert "`@alice`" in out and "<img" not in out
