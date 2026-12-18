from tanuki.commands import Command, parse_command

B = "gko-tanuki"


def p(body):
    return parse_command(body, B, 1000)


def test_review_with_quoted_message():
    assert p('@gko-tanuki review "focus on MPI"') == Command("review", "focus on MPI", False)


def test_review_without_message():
    assert p("@gko-tanuki review") == Command("review", "", False)


def test_case_insensitive_and_curly_quotes():
    assert p("@Gko-Tanuki REVIEW “check the kernels”").message == "check the kernels"


def test_multiline_message():
    assert p("@gko-tanuki review focus on\nthe SYCL files").message == "focus on\nthe SYCL files"


def test_help_and_unknown():
    assert p("@gko-tanuki help").name == "help"
    assert p("@gko-tanuki please").name == "unknown"
    assert p("@gko-tanuki").name == "unknown"


def test_mid_sentence_mention_ignored():
    assert p("thanks @gko-tanuki review") is None


def test_inside_code_block_ignored():
    assert p("```\n@gko-tanuki review\n```") is None


def test_inside_tilde_code_block_ignored():
    assert p("~~~\n@gko-tanuki review\n~~~") is None


def test_inside_quote_ignored():
    assert p("> @gko-tanuki review\nlooks good") is None


def test_first_command_wins():
    assert p("@gko-tanuki help\n@gko-tanuki review").name == "help"


def test_other_bot_name_ignored():
    assert p("@gko-tanukis review") is None


def test_long_message_truncated():
    c = parse_command("@gko-tanuki review " + "x" * 1500, B, 1000)
    assert len(c.message) == 1000 and c.truncated


def test_leading_spaces_and_crlf():
    assert p("  @gko-tanuki review 'x'\r\n") == Command("review", "x", False)


def test_command_after_other_text():
    assert p("Looks interesting.\n\n@gko-tanuki review").name == "review"


def test_tab_after_command_word():
    assert p("@gko-tanuki review\tfocus here") == Command("review", "focus here", False)
