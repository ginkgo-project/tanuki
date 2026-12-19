import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fakes import FakeGitHub, FakeProxyAdmin, fake_run_review
from tanuki import db
from tanuki.config import load_config
from tanuki.github import GitHubError
from tanuki.proxy.usage import Usage
from tanuki.render import failure_reply, marker
from tanuki.worker import Deps, run_job
from tanuki.workspace import Mirror

R = "ginkgo-project/tanuki-playground"
EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

GOOD = {
    "summary": "One issue in g().",
    "findings": [
        {"severity": "important", "rule": "arch.missing-kernel-stub", "path": "src.cpp", "line": 2,
         "start_line": None, "body": "g() needs a stub.", "fix": "Add one to the stub file.",
         "suggestion": "int g() { return 1; }"},
        {"severity": "suggestion", "rule": "other", "path": "README.md", "line": 4,
         "start_line": None, "body": "Mention g().", "fix": "", "suggestion": None},
    ],
    "follow_ups": [], "not_checked": ["SYCL"],
}


@pytest.fixture
def env(tmp_path, ginkgo_like_repo):
    cfg = load_config(EXAMPLE)
    cfg = dataclasses.replace(cfg, state_dir=tmp_path / "state")
    conn = db.connect(cfg.state_dir / "tanuki.db")
    gh = FakeGitHub()
    repo = ginkgo_like_repo
    gh.add_pull(R, 1, head_sha=repo.sha("pr1"), base_ref="develop", base_sha=repo.sha("develop"))
    comment = gh.add_comment(R, 1, "alice", "@gko-tanuki review")
    jid = db.insert_job(conn, comment["id"], R, 1, "alice", "", False, "2026-12-19T11:00:00Z")
    rid = gh.add_reaction(R, comment["id"], "eyes")
    db.set_fields(conn, jid, reaction_id=rid)
    mirror = Mirror(cfg.state_dir / "mirror" / "o" / "r.git", repo.url)
    yield dict(cfg=cfg, conn=conn, gh=gh, repo=repo, comment=comment, job_id=jid, mirror=mirror)
    from tanuki.workspace import remove_tree
    remove_tree(cfg.state_dir)
    conn.close()


def deps(env, run_review, proxy=None):
    return Deps(env["gh"], env["conn"], env["cfg"], lambda repo: env["mirror"], proxy or FakeProxyAdmin(),
                run_review, lambda: NOW)


def run(env, run_review, proxy=None, post=True):
    job = db.claim_next(env["conn"])
    return run_job(job, deps(env, run_review, proxy), post=post), db.get_job(env["conn"], job.id)


def reactions(env):
    return sorted(env["gh"].reactions[env["comment"]["id"]].values())


def bot_replies(env):
    return [c["body"] for c in env["gh"].issue_comments(R, 1) if c["user"]["type"] == "Bot"]


def test_happy_path_posts_review_with_inline_comment(env):
    state, job = run(env, fake_run_review(GOOD))
    assert state == "posted" and job.state == "posted"
    (review,) = env["gh"].reviews[(R, 1)]
    assert review["event"] == "COMMENT" and review["commit_id"] == env["repo"].sha("pr1")
    assert [(c["path"], c["line"]) for c in review["comments"]] == [("src.cpp", 2)]
    assert "```suggestion\nint g() { return 1; }\n```" in review["comments"][0]["body"]
    assert review["comments"][0]["body"].startswith(
        f"🟠 **Important** · [`arch.missing-kernel-stub`](https://github.com/{R}/blob/{job.rules_sha}/"
        "REVIEWING.md#archmissing-kernel-stub-critical-new-kernel-declarations)\n\ng() needs a stub.\n\n"
        "**Fix:** Add one to the stub file.")
    assert "README.md:4" in review["body"] and review["body"].splitlines()[-1] == marker(job.id, job.comment_id)
    assert reactions(env) == ["rocket"]
    assert job.cost_usd == pytest.approx(0.05) and job.input_tokens == 1000 and job.output_tokens == 200
    assert job.review_url == review["html_url"] and job.head_sha == env["repo"].sha("pr1")
    assert (job.base_ref, job.rules_ref, job.rules_sha) == ("develop", "develop", env["repo"].sha("develop"))
    assert bot_replies(env) == []


def test_agent_sees_head_code_and_job_files(env):
    seen = []
    run(env, fake_run_review(GOOD, seen=seen))
    assert "src.cpp" in seen[0]["src_files"] and "pr.diff" in seen[0]["job_files"]
    assert seen[0]["name"] == f"tanuki-job-{env['job_id']}"


def test_proxy_registered_with_budget_and_unregistered(env):
    proxy = FakeProxyAdmin()
    seen = []
    run(env, fake_run_review(GOOD, seen=seen), proxy)
    kind, token, job_id, budget, models = proxy.calls[0]
    assert kind == "register" and job_id == env["job_id"] and len(token) >= 32
    assert budget == env["cfg"].review.budget_per_review_usd and models == ["claude-haiku-5-5"]
    assert seen[0]["token"] == token and ("unregister", token) in proxy.calls and proxy.registered == {}


def test_proxy_unregistered_when_agent_crashes(env):
    proxy = FakeProxyAdmin()
    state, job = run(env, fake_run_review(raises=RuntimeError("boom")), proxy)
    assert state == "failed" and job.error == "internal error" and proxy.registered == {}


def test_timeout_fails_with_reply(env):
    state, job = run(env, fake_run_review(None, timed_out=True, is_error=True))
    assert state == "failed" and job.error == "timed out"
    assert reactions(env) == ["confused"]
    assert bot_replies(env) == [f"Tanuki could not finish this review (timed out; job {job.id}). Please ask again."]


def test_malformed_output_fails(env):
    bad = dict(GOOD, findings=[{"severity": "blocker"}])
    state, job = run(env, fake_run_review(bad))
    assert state == "failed" and job.error == "malformed output"
    state2 = run_job_again(env, fake_run_review(None, is_error=True))
    assert state2.error == "malformed output"


def run_job_again(env, run_review, proxy=None):
    db.set_fields(env["conn"], env["job_id"], state="queued", error=None)
    run(env, run_review, proxy)
    return db.get_job(env["conn"], env["job_id"])


def test_over_budget_reason(env):
    budget = env["cfg"].review.budget_per_review_usd
    proxy = FakeProxyAdmin(Usage(10, 10, 0, 0, budget, 5))
    state, job = run(env, fake_run_review(None, is_error=True, cost_usd=budget), proxy)
    assert state == "failed" and job.error == "over budget"


def test_unprocessable_falls_back_to_body(env):
    env["gh"].reject_inline_once = True
    state, job = run(env, fake_run_review(GOOD))
    assert state == "posted"
    (review,) = env["gh"].reviews[(R, 1)]
    assert review["comments"] == [] and "src.cpp:2" in review["body"]
    assert [c[0] for c in env["gh"].calls].count("create_review") == 2


def test_second_rejection_fails(env):
    gh = env["gh"]
    original = gh.create_review

    def always_422(*a, **k):
        from tanuki.github import Unprocessable
        gh.calls.append(("create_review",))
        raise Unprocessable(422, "nope")
    gh.create_review = always_422
    state, job = run(env, fake_run_review(GOOD))
    assert state == "failed" and job.error == "GitHub rejected the review"
    gh.create_review = original


def ours(env, comment_id=None):
    return marker(env["job_id"], env["comment"]["id"] if comment_id is None else comment_id)


def never_run(*a, **k):
    pytest.fail("the agent must not run")


def test_existing_marker_skips_post(env):
    gh = env["gh"]
    gh.reviews[(R, 1)] = [{"id": 5, "body": f"earlier\n\n{ours(env)}", "html_url": "u-old",
                           "user": {"login": "gko-tanuki[bot]"}, "comments": []}]
    state, job = run(env, never_run)
    assert state == "posted" and job.review_url == "u-old" and len(gh.reviews[(R, 1)]) == 1
    assert reactions(env) == ["rocket"]


def test_marker_posted_by_someone_else_is_ignored(env):
    gh = env["gh"]
    gh.reviews[(R, 1)] = [{"id": 5, "body": f"forged\n\n{ours(env)}", "html_url": "u-forged",
                           "user": {"login": "mallory"}, "comments": []}]
    state, job = run(env, fake_run_review(GOOD))
    assert state == "posted" and job.review_url != "u-forged" and len(gh.reviews[(R, 1)]) == 2


def test_bot_marker_of_another_command_is_ignored(env):
    gh = env["gh"]
    gh.reviews[(R, 1)] = [{"id": 5, "body": f"old\n\n{ours(env, comment_id=12345)}", "html_url": "u-old",
                           "user": {"login": "gko-tanuki[bot]"}, "comments": []}]
    state, job = run(env, fake_run_review(GOOD))
    assert state == "posted" and job.review_url != "u-old" and len(gh.reviews[(R, 1)]) == 2


def test_interrupted_too_often_fails_without_running(env):
    env["conn"].execute("UPDATE jobs SET attempts = 2 WHERE id = ?", (env["job_id"],))
    state, job = run(env, never_run)
    assert state == "failed" and job.error == "interrupted too often"
    assert bot_replies(env) == [failure_reply("interrupted too often", job.id)]


def test_stop_requeues_instead_of_failing(env):
    import threading
    stop = threading.Event()

    def killed(paths, cfg, token, name, transcript):
        stop.set()  # systemd stops the service; podman passes SIGTERM on to the container
        transcript.write_text("")
        from tanuki.runner import AgentResult
        return AgentResult(None, True, None, False, 143, "")
    job = db.claim_next(env["conn"])
    d = dataclasses.replace(deps(env, killed), stop=stop)
    assert run_job(job, d) == "interrupted"
    after = db.get_job(env["conn"], job.id)
    assert after.state == "queued" and after.error is None and after.attempts == 0
    assert bot_replies(env) == [] and reactions(env) == ["eyes"]
    assert not (env["cfg"].state_dir / "work" / str(job.id)).exists()


def test_marker_inside_body_is_not_ours(env):
    gh = env["gh"]
    gh.reviews[(R, 1)] = [{"id": 5, "body": f"quote: {ours(env)}\nmore", "html_url": "u-x",
                           "user": {"login": "gko-tanuki[bot]"}, "comments": []}]
    state, job = run(env, fake_run_review(GOOD))
    assert len(gh.reviews[(R, 1)]) == 2 and job.review_url != "u-x"


def test_server_error_on_post_then_marker_found(env):
    gh = env["gh"]
    original = gh.create_review

    def stored_then_502(repo, number, commit_id, body, comments):
        original(repo, number, commit_id, body, comments)
        raise GitHubError(502, "bad gateway")
    gh.create_review = stored_then_502
    state, job = run(env, fake_run_review(GOOD))
    assert state == "posted" and len(gh.reviews[(R, 1)]) == 1


def test_no_rules_reason(env):
    env["gh"].add_pull(R, 2, head_sha=env["repo"].sha("pr2"), base_ref="release")
    cfg = env["cfg"]
    env["cfg"] = dataclasses.replace(cfg, rules=dataclasses.replace(cfg.rules, fallback_branch="release"))
    db.set_fields(env["conn"], env["job_id"], pr=2)
    state, job = run(env, fake_run_review(GOOD))
    assert state == "failed" and job.error == "no review rules on the target branch or develop"


def test_work_dir_removed_and_logs_written(env):
    state, job = run(env, fake_run_review(GOOD))
    sd = env["cfg"].state_dir
    assert not (sd / "work" / str(job.id)).exists()
    logs = sd / "jobs" / str(job.id)
    for name in ("findings.json", "payload.json", "usage.json", "transcript.jsonl"):
        assert (logs / name).exists(), name
    assert json.loads((logs / "usage.json").read_text())["cost_usd"] == pytest.approx(0.05)
    assert not (logs / "error.txt").exists()


def test_failure_writes_error_file(env):
    state, job = run(env, fake_run_review(raises=RuntimeError("boom")))
    text = (env["cfg"].state_dir / "jobs" / str(job.id) / "error.txt").read_text()
    assert "internal error" in text and "RuntimeError: boom" in text
    assert not (env["cfg"].state_dir / "work" / str(job.id)).exists()


def test_no_post_mode_writes_payload_only(env):
    state, job = run(env, fake_run_review(GOOD), post=False)
    assert state == "posted" and job.state == "posted" and (R, 1) not in env["gh"].reviews
    payload = json.loads((env["cfg"].state_dir / "jobs" / str(job.id) / "payload.json").read_text())
    assert payload["comments"][0]["path"] == "src.cpp" and payload["body"].endswith(marker(job.id, job.comment_id))


def test_command_line_job_gets_no_reactions_or_replies(env):
    conn = env["conn"]
    db.set_fields(conn, env["job_id"], state="posted")
    jid = db.insert_job(conn, -1, R, 1, "", "", False, "2026-12-19T11:00:00Z")
    before = list(env["gh"].reactions[env["comment"]["id"]].values())
    state, job = run(env, fake_run_review(None, timed_out=True, is_error=True))
    assert job.id == jid and state == "failed"
    assert bot_replies(env) == [] and list(env["gh"].reactions[env["comment"]["id"]].values()) == before
