import dataclasses
import json
from pathlib import Path

import pytest

from fakes import FakeProxyAdmin
from tanuki import eval as tev
from tanuki.config import load_config
from tanuki.findings import Finding, Findings
from tanuki.runner import AgentResult
from tanuki.workspace import Mirror, remove_tree

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
EXPECTED = {"rule": "correctness.fix-missing-in-sibling-code", "files": ["jacobi_kernels.dp.cpp", "dpcpp"],
            "words": "dpcpp|sycl|dp\\.cpp"}


def f(severity="important", path="dpcpp/preconditioner/jacobi_kernels.dp.cpp", body="The SYCL kernel misses it.",
      rule="correctness.fix-missing-in-sibling-code", suggestion=None, fix=""):
    return Finding(severity, rule, path, 10, None, body, suggestion, fix)


def found(*xs):
    return Findings("s", list(xs), [], [])


def case(expected=EXPECTED):
    return tev.Case("rule-sibling", "a" * 40, "diff", expected)


def test_score_pass_and_fail():
    s = tev.score(case(), found(f(), f(path="core/x.cpp", body="unrelated", rule="other")))
    assert s.passed is True and s.kind == "rule" and s.findings == 2 and s.critical_important == 2
    assert s.matching_rule_ids == ["correctness.fix-missing-in-sibling-code"]
    assert tev.score(case(), found(f(path="core/x.cpp", body="unrelated"))).passed is False
    assert tev.score(case(), found(f(body="nothing here", path="omp/jacobi.cpp"))).passed is False


def test_words_may_match_path_or_rule_like_the_text_scorer():
    s = tev.score(case(), found(f(body="Missing in the sibling.", path="dpcpp/jacobi_kernels.dp.cpp")))
    assert s.passed is True


def test_words_may_match_the_fix():
    c = tev.Case("rule-race", "a" * 40, "diff", {"rule": "x", "files": ["a.cpp"], "words": "atomic"})
    assert tev.score(c, found(f(path="core/a.cpp", body="A race.", rule="other", fix="Use an atomic add."))).passed


def test_score_ignores_suggestions():
    s = tev.score(case(), found(f(severity="suggestion")))
    assert s.passed is False and s.findings == 1 and s.critical_important == 0


def test_score_without_output_fails():
    s = tev.score(case(), None)
    assert s.passed is False and s.findings == 0


def test_control_case_counts_findings():
    s = tev.score(case(expected=None), found(f(), f(severity="suggestion")))
    assert s.kind == "control" and s.passed is None and s.findings == 2 and s.critical_important == 1


def test_load_cases_reads_three_files(tmp_path):
    a = tmp_path / "seed-x"
    a.mkdir()
    (a / "change.diff").write_text("d")
    (a / "base").write_text("b" * 40 + "\n")
    (a / "expected.json").write_text(json.dumps(EXPECTED))
    n = tmp_path / "neg-y"
    n.mkdir()
    (n / "change.diff").write_text("e")
    (n / "base").write_text("c" * 40)
    cases = tev.load_cases(tmp_path)
    assert [(c.name, c.base, c.diff, c.expected) for c in cases] == [
        ("neg-y", "c" * 40, "e", None), ("seed-x", "b" * 40, "d", EXPECTED)]


def test_report_totals():
    scores = [tev.CaseScore("seed-a", "rule", True, 2, 1, ["r"]), tev.CaseScore("seed-b", "rule", False, 0, 0, []),
              tev.CaseScore("neg-a", "control", None, 3, 1, []), tev.CaseScore("neg-b", "control", None, 1, 0, [])]
    text = tev.report(scores)
    assert "| seed-a | rule | PASS | 2 | 1 | r |" in text and "| seed-b | rule | FAIL | 0 | 0 |  |" in text
    assert "Rule cases passed: 1 of 2." in text
    assert "Control cases: 4 findings, 1 critical or important, on 2 cases." in text


def test_run_eval_builds_head_tree_and_scores(tmp_path, ginkgo_like_repo, monkeypatch):
    repo = ginkgo_like_repo
    cfg = dataclasses.replace(load_config(EXAMPLE), state_dir=tmp_path / "state")
    mirror = Mirror(tmp_path / "m.git", repo.url)
    mirror.fetch(["+refs/heads/develop:refs/heads/develop", "+refs/heads/release:refs/heads/release"])
    diff = ("diff --git a/src.cpp b/src.cpp\n--- a/src.cpp\n+++ b/src.cpp\n@@ -1 +1,2 @@\n"
            "-int f() { return 1; }\n+int f() { return 5; }\n+int h();\n")
    cases = [tev.Case("seed-one", repo.sha("release"), diff,
                      {"rule": "other", "files": ["src.cpp"], "words": "return 5"})]
    seen = {}

    def fake_run(paths, cfg_, token, name, transcript):
        seen["src"] = (paths.src_dir / "src.cpp").read_text()
        seen["has_rules_in_src"] = (paths.src_dir / "REVIEWING.md").exists()
        seen["diff"] = (paths.job_dir / "pr.diff").read_text()
        seen["pr"] = json.loads((paths.job_dir / "pr.json").read_text())
        transcript.write_text("")
        return AgentResult({"summary": "s", "findings": [{"severity": "critical", "rule": "other",
                            "path": "src.cpp", "line": 1, "start_line": None, "body": "now return 5",
                            "fix": "", "suggestion": None}], "follow_ups": [], "not_checked": []},
                           False, 0.01, False, 0, "")
    monkeypatch.setattr(tev, "run_review", fake_run)
    proxy = FakeProxyAdmin()
    (score,) = tev.run_eval(cfg, cases, mirror, repo.sha("develop"), proxy)
    assert score.passed is True
    assert seen["src"] == "int f() { return 5; }\nint h();\n" and seen["has_rules_in_src"]
    assert seen["diff"] == diff and seen["pr"]["number"] == 0 and seen["pr"]["title"] == "seed-one"
    assert proxy.registered == {} and not (cfg.state_dir / "work" / "eval-seed-one").exists()
    remove_tree(cfg.state_dir)


def test_run_eval_case_that_does_not_apply(tmp_path, ginkgo_like_repo, monkeypatch):
    repo = ginkgo_like_repo
    cfg = dataclasses.replace(load_config(EXAMPLE), state_dir=tmp_path / "state")
    mirror = Mirror(tmp_path / "m.git", repo.url)
    mirror.fetch(["+refs/heads/develop:refs/heads/develop"])
    bad = "diff --git a/nope.cpp b/nope.cpp\n--- a/nope.cpp\n+++ b/nope.cpp\n@@ -1 +1 @@\n-x\n+y\n"
    monkeypatch.setattr(tev, "run_review", lambda *a: pytest.fail("must not run"))
    (score,) = tev.run_eval(cfg, [tev.Case("seed-bad", repo.sha("develop"), bad, EXPECTED)], mirror,
                            repo.sha("develop"), FakeProxyAdmin())
    assert score.passed is False and score.error and "apply" in score.error
    remove_tree(cfg.state_dir)
