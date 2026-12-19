import copy
import os
import re
from pathlib import Path

import pytest

from tanuki.diffmap import parse_diff
from tanuki.findings import (
    Finding, FindingsError, load_schema, parse_findings, plan_review, rule_anchors, rule_ids,
)

VALID = {
    "summary": "One problem.",
    "findings": [{
        "severity": "important", "rule": "arch.missing-kernel-stub", "path": "core/a.cpp",
        "line": 12, "start_line": None, "body": "Missing stub.", "fix": "Add the stub.",
        "suggestion": None,
    }],
    "follow_ups": ["check SYCL"],
    "not_checked": [],
}

REVIEWING = """\
## <area>.<slug> (<severity>, <scope>)

## Rules

## arch.polymorphic-object-in-kernel-module (critical, reference/ omp/)

text

## correctness.data-shared-between-threads (important, parallel code)
"""

DIFF = parse_diff("""\
diff --git a/core/a.cpp b/core/a.cpp
--- a/core/a.cpp
+++ b/core/a.cpp
@@ -10,3 +10,5 @@
 a
+b
+c
 d
 e
@@ -40,2 +42,3 @@
 x
+y
 z
diff --git a/old.cpp b/old.cpp
deleted file mode 100644
--- a/old.cpp
+++ /dev/null
@@ -1,2 +0,0 @@
-a
-b
""")
RULES = {"arch.missing-kernel-stub", "correctness.data-shared-between-threads"}


def f(path="core/a.cpp", line=11, severity="important", start_line=None,
      suggestion=None, rule="arch.missing-kernel-stub", body="b", fix=""):
    return Finding(severity, rule, path, line, start_line, body, suggestion, fix)


def plan(*findings, max_inline=30):
    from tanuki.findings import Findings
    return plan_review(Findings("s", list(findings), [], []), DIFF, RULES, max_inline)


def test_valid_output_parses():
    out = parse_findings(VALID)
    assert out.summary == "One problem." and out.follow_ups == ["check SYCL"]
    assert out.findings[0] == Finding("important", "arch.missing-kernel-stub", "core/a.cpp", 12, None,
                                      "Missing stub.", None, "Add the stub.")


def test_schema_file_is_strict():
    schema = load_schema()
    assert schema["additionalProperties"] is False
    assert schema["properties"]["findings"]["items"]["additionalProperties"] is False


def test_missing_field_rejected():
    data = copy.deepcopy(VALID)
    del data["findings"][0]["line"]
    with pytest.raises(FindingsError):
        parse_findings(data)


def test_missing_fix_rejected():
    data = copy.deepcopy(VALID)
    del data["findings"][0]["fix"]
    with pytest.raises(FindingsError):
        parse_findings(data)


def test_bad_severity_rejected():
    data = copy.deepcopy(VALID)
    data["findings"][0]["severity"] = "blocker"
    with pytest.raises(FindingsError):
        parse_findings(data)


def test_extra_field_rejected():
    data = copy.deepcopy(VALID)
    data["event"] = "APPROVE"
    with pytest.raises(FindingsError):
        parse_findings(data)


def test_rule_ids_from_headings():
    assert rule_ids(REVIEWING) == {"arch.polymorphic-object-in-kernel-module", "correctness.data-shared-between-threads"}


def test_rule_ids_of_real_reviewing_md():
    """Set TANUKI_REVIEWING_MD to a Ginkgo REVIEWING.md to check every rule heading parses."""
    path = os.environ.get("TANUKI_REVIEWING_MD")
    if not path:
        pytest.skip("TANUKI_REVIEWING_MD not set")
    text = Path(path).read_text()
    # Every "## <id> (" heading except the format's own placeholder, `<area>.<slug>`.
    headings = set(re.findall(r"^## ([^\s<>]+\.[^\s<>]+) \(", text, re.M))
    assert headings and rule_ids(text) == headings
    assert set(rule_anchors(text)) == headings


# Headings of Ginkgo's REVIEWING.md and the anchors GitHub gave them (checked 2026-12-19).
GITHUB_ANCHORS = """\
## arch.mpi-in-backend-file (critical, .cu .cuh .hip.cpp .dp.cpp and kernel modules)

## build.preprocessor-branch-not-built (important, diffs adding #if or #ifdef branches)

## correctness.host-access-to-device-data (critical, core/ and include/ginkgo/)

## api.internal-in-public-header (important, `include/ginkgo/`)

```
## arch.in-a-fence (critical, all code)
```
"""


def test_rule_anchors_match_github():
    assert rule_anchors(GITHUB_ANCHORS) == {
        "arch.mpi-in-backend-file": "archmpi-in-backend-file-critical-cu-cuh-hipcpp-dpcpp-and-kernel-modules",
        "build.preprocessor-branch-not-built":
            "buildpreprocessor-branch-not-built-important-diffs-adding-if-or-ifdef-branches",
        "correctness.host-access-to-device-data":
            "correctnesshost-access-to-device-data-critical-core-and-includeginkgo",
        "api.internal-in-public-header": "apiinternal-in-public-header-important-includeginkgo",
    }


def test_rule_anchor_after_same_slug_gets_suffix():
    text = "# archx-critical-a\n\n## arch.x (critical, a)\n"
    assert rule_anchors(text) == {"arch.x": "archx-critical-a-1"}


def test_unknown_rule_becomes_other():
    assert plan(f(rule="made.up")).inline[0].rule == "other"


def test_paths_normalized_and_outside_lines_go_to_body():
    p = plan(
        f(path="/src/core/a.cpp", line=11),
        f(path="./core/a.cpp", line=43),
        f(path="core/a.cpp", line=30),
        f(path="old.cpp", line=1),
        f(path="core/other.cpp", line=5),
    )
    assert [(x.path, x.line) for x in p.inline] == [("core/a.cpp", 11), ("core/a.cpp", 43)]
    assert sorted((x.path, x.line) for x in p.outside) == [("core/a.cpp", 30), ("core/other.cpp", 5), ("old.cpp", 1)]


def test_range_within_hunk_stays_inline():
    assert plan(f(start_line=10, line=14)).inline


def test_range_across_hunks_goes_outside():
    p = plan(f(start_line=12, line=43))
    assert not p.inline and p.outside[0].line == 43


def test_single_line_range_stays_inline_with_suggestion():
    (x,) = plan(f(start_line=11, line=11, suggestion="x = 1;")).inline
    assert x.start_line is None and x.suggestion == "x = 1;"


def test_start_line_after_line_goes_outside():
    assert not plan(f(start_line=12, line=11)).inline


def test_merge_keeps_range_with_its_suggestion():
    p = plan(f(line=12, body="A"), f(line=12, start_line=10, body="B", suggestion="l10\nl11\nl12"))
    (m,) = p.inline
    assert (m.start_line, m.suggestion) == (10, "l10\nl11\nl12") and m.body == "A\n\nB"
    p = plan(f(line=12, start_line=10, body="A"), f(line=12, body="B", suggestion="x"))
    (m,) = p.inline
    assert (m.start_line, m.suggestion) == (None, "x")


def test_line_zero_accepted_and_goes_to_body():
    data = {"summary": "s", "follow_ups": [], "not_checked": [], "findings": [
        {"severity": "important", "rule": "other", "path": "core/a.cpp", "line": 0, "start_line": 0,
         "body": "The whole file.", "fix": "", "suggestion": "x"}]}
    p = plan_review(parse_findings(data), DIFF, RULES, 30)
    assert not p.inline and p.outside[0].line == 0 and p.outside[0].start_line is None
    assert p.outside[0].suggestion is None


def test_suggestion_dropped_when_outside():
    p = plan(f(line=30, suggestion="x = 1;"))
    assert p.outside[0].suggestion is None


def test_suggestion_kept_when_inline():
    assert plan(f(line=11, suggestion="x = 1;")).inline[0].suggestion == "x = 1;"


def test_duplicates_merged():
    p = plan(f(line=11, severity="suggestion", body="one", suggestion="s1", fix="f1"),
             f(line=11, severity="critical", body="two", suggestion="s2", fix="f2"))
    assert len(p.inline) == 1
    m = p.inline[0]
    assert m.severity == "critical" and m.body == "one\n\ntwo" and m.suggestion == "s1"
    assert m.fix == "f1\n\nf2"


def test_merge_skips_empty_fixes():
    (m,) = plan(f(line=11, fix=""), f(line=11, fix="f2"), f(line=11, fix=" ")).inline
    assert m.fix == "f2"


def test_sorted_by_severity_path_line():
    p = plan(f(line=43, severity="suggestion"), f(line=12, severity="critical"), f(line=11, severity="critical"))
    assert [(x.severity, x.line) for x in p.inline] == [("critical", 11), ("critical", 12), ("suggestion", 43)]


def test_inline_cap_keeps_most_severe():
    body = "".join(f"+{i}\n" for i in range(40))
    diff = parse_diff(f"diff --git a/big.cpp b/big.cpp\n--- a/big.cpp\n+++ b/big.cpp\n@@ -0,0 +1,40 @@\n{body}")
    findings = [f(path="big.cpp", line=i, severity="suggestion") for i in range(1, 31)]
    findings.append(f(path="big.cpp", line=40, severity="critical"))
    from tanuki.findings import Findings
    p = plan_review(Findings("s", findings, [], []), diff, RULES, 30)
    assert len(p.inline) == 30 and len(p.outside) == 1
    assert p.inline[0].severity == "critical" and p.outside[0].line == 30


def test_schema_has_no_meta_schema_key():
    # Claude Code's --json-schema validator rejects the 2020-12 meta-schema URI.
    assert "$schema" not in load_schema()
