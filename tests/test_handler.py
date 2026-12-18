import dataclasses
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fakes import FakeGitHub
from tanuki import db
from tanuki.config import AuthConfig, load_config
from tanuki.github import GitHubError
from tanuki.handler import CommandHandler, Outcome
from tanuki.auth import is_maintainer
from tanuki.render import REPLIES

R = "ginkgo-project/tanuki-playground"
NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


@pytest.fixture
def cfg():
    return load_config(EXAMPLE)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture
def gh():
    g = FakeGitHub(now="2026-12-19T11:59:00Z")
    g.add_pull(R, 5, author="outsider")
    g.add_pull(R, 6, author="alice", state="closed")
    return g


def handler(gh, conn, cfg):
    return CommandHandler(gh, conn, cfg, lambda: NOW)


def comment(gh, body='@gko-tanuki review "focus on MPI"', user="alice", association="MEMBER", pr=5, **kw):
    return gh.add_comment(R, pr, user, body, association=association, **kw)


def replies(gh, pr=5):
    return [c["body"] for c in gh.issue_comments(R, pr) if c["user"]["type"] == "Bot"]


def test_queued(gh, conn, cfg):
    c = comment(gh)
    assert handler(gh, conn, cfg).handle(R, c) is Outcome.QUEUED
    job = db.get_job(conn, db.active_job_for_pr(conn, R, 5))
    assert (job.comment_id, job.requester, job.message, job.message_truncated) == (c["id"], "alice", "focus on MPI", False)


def test_queued_reacts_eyes_and_stores_reaction(gh, conn, cfg):
    c = comment(gh)
    handler(gh, conn, cfg).handle(R, c)
    (rid, content), = gh.reactions[c["id"]].items()
    assert content == "eyes"
    assert db.get_job(conn, db.active_job_for_pr(conn, R, 5)).reaction_id == rid


def test_reaction_failure_still_queues(gh, conn, cfg):
    gh.fail["add_reaction"] = GitHubError(502, "down")
    assert handler(gh, conn, cfg).handle(R, comment(gh)) is Outcome.QUEUED


def test_bot_ignored(gh, conn, cfg):
    c = comment(gh, user="other-bot[bot]", user_type="Bot")
    assert handler(gh, conn, cfg).handle(R, c) is Outcome.IGNORED


def test_no_command_ignored(gh, conn, cfg):
    assert handler(gh, conn, cfg).handle(R, comment(gh, body="looks good")) is Outcome.IGNORED
    assert replies(gh) == []


def test_help(gh, conn, cfg):
    assert handler(gh, conn, cfg).handle(R, comment(gh, body="@gko-tanuki help")) is Outcome.HELP
    assert "Reviews waiting: 0." in replies(gh)[0]


def test_unknown_gets_help(gh, conn, cfg):
    assert handler(gh, conn, cfg).handle(R, comment(gh, body="@gko-tanuki please")) is Outcome.HELP


def test_not_maintainer(gh, conn, cfg):
    c = comment(gh, user="outsider", association="CONTRIBUTOR")
    assert handler(gh, conn, cfg).handle(R, c) is Outcome.NOT_MAINTAINER
    assert replies(gh) == [REPLIES["not_maintainer"]]


def test_not_maintainer_replied_once(gh, conn, cfg):
    h = handler(gh, conn, cfg)
    h.handle(R, comment(gh, user="outsider", association="NONE"))
    assert h.handle(R, comment(gh, user="outsider", association="NONE")) is Outcome.NOT_MAINTAINER_REPEAT
    assert replies(gh) == [REPLIES["not_maintainer"]]


def test_requester_not_pr_author_is_checked(gh, conn, cfg):
    gh.add_pull(R, 7, author="alice")
    h = handler(gh, conn, cfg)
    assert h.handle(R, comment(gh, user="alice", pr=5)) is Outcome.QUEUED
    assert h.handle(R, comment(gh, user="outsider", association="CONTRIBUTOR", pr=7)) is Outcome.NOT_MAINTAINER


def test_missed(gh, conn, cfg):
    c = comment(gh, created_at="2026-12-18T11:59:59Z")
    assert handler(gh, conn, cfg).handle(R, c) is Outcome.MISSED
    assert replies(gh) == [REPLIES["missed"]] and db.queue_length(conn) == 0


def test_missed_not_said_to_outsiders(gh, conn, cfg):
    c = comment(gh, user="outsider", association="NONE", created_at="2026-12-17T00:00:00Z")
    assert handler(gh, conn, cfg).handle(R, c) is Outcome.NOT_MAINTAINER


def test_not_open_pr(gh, conn, cfg):
    assert handler(gh, conn, cfg).handle(R, comment(gh, pr=6)) is Outcome.NOT_OPEN_PR
    assert replies(gh, 6) == [REPLIES["not_open_pr"]]


def test_plain_issue_is_not_open_pr(gh, conn, cfg):
    assert handler(gh, conn, cfg).handle(R, comment(gh, pr=99)) is Outcome.NOT_OPEN_PR


def test_budget(gh, conn, cfg):
    old = db.insert_job(conn, 1, R, 9, "alice", "", False, "2026-12-02T00:00:00Z")
    db.set_fields(conn, old, state="posted", cost_usd=cfg.review.monthly_budget_usd)
    assert handler(gh, conn, cfg).handle(R, comment(gh)) is Outcome.BUDGET
    assert replies(gh) == [REPLIES["budget"]]


def test_two_commands_same_pr_one_job(gh, conn, cfg):
    h = handler(gh, conn, cfg)
    assert h.handle(R, comment(gh)) is Outcome.QUEUED
    assert h.handle(R, comment(gh, body="@gko-tanuki review")) is Outcome.IN_PROGRESS
    assert replies(gh) == [REPLIES["in_progress"]] and db.queue_length(conn) == 1


def test_same_comment_twice_ignored(gh, conn, cfg):
    h = handler(gh, conn, cfg)
    c = comment(gh)
    assert h.handle(R, c) is Outcome.QUEUED
    db.set_fields(conn, db.active_job_for_pr(conn, R, 5), state="posted")
    assert h.handle(R, c) is Outcome.IGNORED


def test_allowlist_overrides_teams(gh, conn, cfg):
    gh.team_members.add(("ginkgo-project", "core", "bob"))
    auth = AuthConfig(teams=("ginkgo-project/core",), allowlist=("Alice",))
    assert is_maintainer(gh, "alice", "NONE", auth) is True
    assert is_maintainer(gh, "bob", "OWNER", auth) is False


def test_teams_override_association(gh):
    gh.team_members.add(("ginkgo-project", "core", "bob"))
    auth = AuthConfig(teams=("ginkgo-project/reviewers", "ginkgo-project/core"))
    assert is_maintainer(gh, "bob", "NONE", auth) is True
    assert is_maintainer(gh, "carol", "OWNER", auth) is False


def test_association_default():
    auth = AuthConfig()
    assert all(is_maintainer(None, "x", a, auth) for a in ("OWNER", "MEMBER", "COLLABORATOR"))
    assert not any(is_maintainer(None, "x", a, auth) for a in ("CONTRIBUTOR", "FIRST_TIMER", "NONE"))


def test_handler_uses_allowlist(gh, conn, cfg):
    cfg = dataclasses.replace(cfg, auth=AuthConfig(allowlist=("bob",)))
    assert handler(gh, conn, cfg).handle(R, comment(gh, user="alice", association="OWNER")) is Outcome.NOT_MAINTAINER
