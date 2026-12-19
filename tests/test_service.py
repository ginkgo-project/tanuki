import dataclasses
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fakes import FakeGitHub, FakeProxyAdmin, fake_run_review
from tanuki import db
from tanuki.config import load_config
from tanuki.github import GitHubError
from tanuki.service import Service
from tanuki.worker import Deps
from tanuki.workspace import Mirror, remove_tree

R = "ginkgo-project/tanuki-playground"
EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
GOOD = {"summary": "Fine.", "findings": [{"severity": "important", "rule": "other", "path": "src.cpp",
        "line": 2, "start_line": None, "body": "Check g().", "fix": "", "suggestion": None}],
        "follow_ups": [], "not_checked": []}


def wait_for(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def env(tmp_path, ginkgo_like_repo):
    cfg = load_config(EXAMPLE)
    cfg = dataclasses.replace(cfg, state_dir=tmp_path / "state",
                              github=dataclasses.replace(cfg.github, poll_interval_s=1),
                              review=dataclasses.replace(cfg.review, concurrency=2))
    gh = FakeGitHub()
    repo = ginkgo_like_repo
    gh.add_pull(R, 1, head_sha=repo.sha("pr1"), base_ref="develop", base_sha=repo.sha("develop"))
    conn = db.connect(cfg.state_dir / "tanuki.db")
    mirror = Mirror(cfg.state_dir / "mirror" / "o" / "r.git", repo.url)
    deps = Deps(gh, conn, cfg, lambda r: mirror, FakeProxyAdmin(), fake_run_review(GOOD),
                lambda: datetime.now(timezone.utc))
    yield dict(cfg=cfg, gh=gh, conn=conn, deps=deps)
    remove_tree(cfg.state_dir)
    conn.close()


class Running:
    def __init__(self, service):
        self.stop = threading.Event()
        self.thread = threading.Thread(target=service.run, args=(self.stop,))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=10)
        assert not self.thread.is_alive(), "service did not stop within its poll interval"


def test_comment_to_review_end_to_end(env):
    gh, conn = env["gh"], env["conn"]
    with Running(Service(env["cfg"], env["deps"])):
        assert wait_for(lambda: db.get_poll_state(conn, R) is not None)
        gh.add_comment(R, 1, "alice", '@gko-tanuki review "check g"',
                       created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert wait_for(lambda: len(gh.reviews.get((R, 1), [])) == 1)
        assert wait_for(lambda: conn.execute("SELECT state FROM jobs").fetchone()[0] == "posted")
    assert len(gh.reviews[(R, 1)]) == 1


def test_restart_requeues_and_completes(env):
    conn = env["conn"]
    jid = db.insert_job(conn, 5, R, 1, "alice", "", False, "2026-12-19T10:00:00Z")
    db.set_fields(conn, jid, state="running")
    with Running(Service(env["cfg"], env["deps"])):
        assert wait_for(lambda: db.get_job(conn, jid).state == "posted")


def test_poll_error_does_not_stop_service(env):
    gh, conn = env["gh"], env["conn"]
    original = gh.list_comments_since
    failures = []

    def flaky(*a, **k):
        if len(failures) < 2:
            failures.append(1)
            raise GitHubError(502, "bad gateway")
        return original(*a, **k)
    gh.list_comments_since = flaky
    with Running(Service(env["cfg"], env["deps"])):
        assert wait_for(lambda: db.get_poll_state(conn, R) is not None)
        gh.add_comment(R, 1, "alice", "@gko-tanuki help",
                       created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert wait_for(lambda: any("Tanuki commands" in c["body"] for c in gh.issue_comments(R, 1)), 30)
    assert len(failures) == 2


def test_handler_error_is_retried(env):
    gh, conn = env["gh"], env["conn"]
    gh.fail["get_pull"] = GitHubError(502, "bad gateway")
    with Running(Service(env["cfg"], env["deps"])):
        assert wait_for(lambda: db.get_poll_state(conn, R) is not None)
        gh.add_comment(R, 1, "alice", "@gko-tanuki review",
                       created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert wait_for(lambda: len(gh.reviews.get((R, 1), [])) == 1, 30)


def test_cleanup_removes_old_logs_only(env):
    cfg, conn = env["cfg"], env["conn"]
    sd = cfg.state_dir
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    old_t = (now - timedelta(days=cfg.log_retention_days + 1)).timestamp()
    for name in ("1", "2"):
        (sd / "jobs" / name).mkdir(parents=True)
        (sd / "jobs" / name / "usage.json").write_text("{}")
    os.utime(sd / "jobs" / "1", (old_t, old_t))
    done = db.insert_job(conn, 1, R, 1, "a", "", False, "2026-12-19T10:00:00Z")
    active = db.insert_job(conn, 2, R, 2, "a", "", False, "2026-12-19T10:00:00Z")
    db.set_fields(conn, done, state="posted")
    db.set_fields(conn, active, state="running")
    for jid in (done, active, 99):
        (sd / "work" / str(jid) / "src").mkdir(parents=True)
    removed = Service(cfg, env["deps"]).cleanup_logs(now)
    assert not (sd / "jobs" / "1").exists() and (sd / "jobs" / "2").exists()
    assert not (sd / "work" / str(done)).exists() and not (sd / "work" / "99").exists()
    assert (sd / "work" / str(active)).exists()
    assert removed == 3


def test_stopping_service_requeues_running_job(env):
    from tanuki.runner import AgentResult
    conn = env["conn"]
    release = threading.Event()

    def killed_on_stop(paths, cfg, token, name, transcript):
        release.wait(20)  # until the service is told to stop; then the container dies
        transcript.write_text("")
        return AgentResult(None, True, None, False, 143, "")
    jid = db.insert_job(conn, 5, R, 1, "alice", "", False, "2026-12-19T10:00:00Z")
    deps = dataclasses.replace(env["deps"], run_review=killed_on_stop)
    stop = threading.Event()
    t = threading.Thread(target=Service(env["cfg"], deps).run, args=(stop,))
    t.start()
    assert wait_for(lambda: db.get_job(conn, jid).state == "running")
    stop.set()
    release.set()
    t.join(timeout=15)
    assert not t.is_alive()
    job = db.get_job(conn, jid)
    assert job.state == "queued" and job.error is None
    assert not [c for c in env["gh"].issue_comments(R, 1) if "could not finish" in c["body"]]


def test_worker_survives_run_job_exception(env, monkeypatch):
    from tanuki import service as service_mod
    conn = env["conn"]
    real = service_mod.run_job
    calls = []

    def flaky(job, deps, post=True):
        calls.append(job.id)
        if len(calls) == 1:
            raise OSError("disk full")
        return real(job, deps, post)
    monkeypatch.setattr(service_mod, "run_job", flaky)
    cfg = dataclasses.replace(env["cfg"], review=dataclasses.replace(env["cfg"].review, concurrency=1))
    first = db.insert_job(conn, 5, R, 1, "alice", "", False, "2026-12-19T10:00:00Z")
    second = db.insert_job(conn, 6, R, 1, "alice", "", False, "2026-12-19T10:00:01Z")
    with Running(Service(cfg, env["deps"])):
        assert wait_for(lambda: db.get_job(conn, second).state == "posted", 30)
    assert calls[0] == first and db.get_job(conn, first).state == "preparing"
