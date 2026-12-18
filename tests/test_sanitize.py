import re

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
