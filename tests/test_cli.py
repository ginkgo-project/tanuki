import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fakes import FakeGitHub, FakeProxyAdmin, fake_run_review
from tanuki import cli, db
from tanuki.worker import Deps
from tanuki.workspace import Mirror, remove_tree

R = "ginkgo-project/tanuki-playground"
EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
GOOD = {"summary": "Fine.", "findings": [{"severity": "important", "rule": "other", "path": "src.cpp",
        "line": 2, "start_line": None, "body": "Check g().", "fix": "", "suggestion": None}],
        "follow_ups": [], "not_checked": []}


@pytest.fixture
def setup(tmp_path, ginkgo_like_repo, monkeypatch):
    state = tmp_path / "state"
    config = tmp_path / "config.toml"
    config.write_text(EXAMPLE.read_text().replace('state_dir = "var"', f'state_dir = "{state}"'))
    gh = FakeGitHub()
    repo = ginkgo_like_repo
    gh.add_pull(R, 1, head_sha=repo.sha("pr1"), base_ref="develop", base_sha=repo.sha("develop"))

    def build_deps(cfg):
        mirror = Mirror(cfg.state_dir / "mirror" / "o" / "r.git", repo.url)
        return Deps(gh, db.connect(cfg.state_dir / "tanuki.db"), cfg, lambda r: mirror, FakeProxyAdmin(),
                    fake_run_review(GOOD), lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(cli, "build_deps", build_deps)
    yield dict(config=config, gh=gh, state=state)
    remove_tree(state)


def test_cli_review_pr_prints_payload(setup, capsys):
    rc = cli.main(["review-pr", "--config", str(setup["config"]), "--repo", R, "--pr", "1",
                   "--message", "look at g"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["comments"][0]["path"] == "src.cpp" and "**Focus:** look at g" in payload["body"]
    assert (R, 1) not in setup["gh"].reviews
    conn = db.connect(setup["state"] / "tanuki.db")
    (comment_id, requester), = conn.execute("SELECT comment_id, requester FROM jobs").fetchall()
    assert comment_id < 0 and requester == ""


def test_cli_review_pr_post(setup, capsys):
    rc = cli.main(["review-pr", "--config", str(setup["config"]), "--repo", R, "--pr", "1", "--post"])
    assert rc == 0 and len(setup["gh"].reviews[(R, 1)]) == 1
    assert "requested from the command line" in setup["gh"].reviews[(R, 1)][0]["body"]


def test_cli_review_pr_unknown_repo(setup, capsys):
    rc = cli.main(["review-pr", "--config", str(setup["config"]), "--repo", "other/repo", "--pr", "1"])
    assert rc == 2 and "not in github.repos" in capsys.readouterr().err


def test_cli_bad_config(tmp_path, capsys):
    bad = tmp_path / "bad.toml"
    bad.write_text("nonsense = 1\n")
    assert cli.main(["serve", "--config", str(bad)]) == 2
    assert "unknown top-level key" in capsys.readouterr().err


def make_case(root, name, base, expected=None):
    d = root / name
    d.mkdir(parents=True)
    (d / "base").write_text(base + "\n")
    (d / "change.diff").write_text("diff --git a/src.cpp b/src.cpp\n--- a/src.cpp\n+++ b/src.cpp\n"
                                   "@@ -1 +1 @@\n-int f() { return 1; }\n+int f() { return 7; }\n")
    if expected:
        (d / "expected.json").write_text(json.dumps(expected))


def test_cli_eval_writes_report(setup, ginkgo_like_repo, tmp_path, monkeypatch, capsys):
    from tanuki import eval as tev
    from tanuki.runner import AgentResult
    cases = tmp_path / "cases"
    base = ginkgo_like_repo.sha("develop")
    make_case(cases, "seed-a", base, {"rule": "other", "files": ["src.cpp"], "words": "seven"})
    make_case(cases, "neg-b", base)
    monkeypatch.setattr(tev, "run_review", lambda *a: AgentResult(GOOD, False, 0.01, False, 0, ""))
    out = tmp_path / "report.md"
    rc = cli.main(["eval", "--config", str(setup["config"]), "--cases", str(cases), "--rules-ref", "develop",
                   "--out", str(out)])
    assert rc == 0
    text = out.read_text()
    assert "| seed-a | rule | FAIL |" in text and "| neg-b | control | - | 1 | 1 |" in text
    assert text in capsys.readouterr().out
    rc = cli.main(["eval", "--config", str(setup["config"]), "--cases", str(cases), "--rules-ref", "develop",
                   "--only", "neg-b"])
    assert rc == 0 and "seed-a" not in capsys.readouterr().out


def test_cli_eval_unknown_case(setup, tmp_path, capsys):
    (tmp_path / "cases").mkdir()
    rc = cli.main(["eval", "--config", str(setup["config"]), "--cases", str(tmp_path / "cases"),
                   "--rules-ref", "develop", "--only", "nope"])
    assert rc == 2 and "no cases" in capsys.readouterr().err
