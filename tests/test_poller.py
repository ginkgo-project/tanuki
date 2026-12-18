from datetime import datetime, timezone

import pytest

from fakes import FakeGitHub
from tanuki import db
from tanuki.poller import Poller

R = "o/r"
NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture
def gh():
    g = FakeGitHub()
    g.add_comment(R, 1, "alice", "old", created_at="2026-12-01T00:00:00Z")
    return g


def test_first_poll_skips_history(gh, conn):
    p = Poller(gh, conn, lambda: NOW)
    assert p.poll_once(R) == []
    s = db.get_poll_state(conn, R)
    assert s.last_id == gh.comments[R][0]["id"] and s.since == "2026-12-19T11:50:00Z"
    assert p.poll_once(R) == []


def test_new_comments_returned_once(gh, conn):
    p = Poller(gh, conn, lambda: NOW)
    p.poll_once(R)
    a = gh.add_comment(R, 1, "bob", "@gko-tanuki review", created_at="2026-12-19T12:00:05Z")
    b = gh.add_comment(R, 2, "bob", "@gko-tanuki help", created_at="2026-12-19T12:00:06Z")
    assert [c["id"] for c in p.poll_once(R)] == [a["id"], b["id"]]
    assert p.poll_once(R) == []


def test_edited_old_comment_not_returned(gh, conn):
    p = Poller(gh, conn, lambda: NOW)
    p.poll_once(R)
    new = gh.add_comment(R, 1, "bob", "x", created_at="2026-12-19T12:00:05Z")
    p.poll_once(R)
    gh.comments[R][0]["updated_at"] = "2026-12-19T12:05:00Z"
    gh.comments[R][0]["body"] = "@gko-tanuki review"
    new["updated_at"] = "2026-12-19T12:05:00Z"
    assert p.poll_once(R) == []


def test_not_modified_keeps_state(gh, conn):
    p = Poller(gh, conn, lambda: NOW)
    p.poll_once(R)
    gh.add_comment(R, 1, "bob", "x", created_at="2026-12-19T12:00:05Z")
    p.poll_once(R)
    before = db.get_poll_state(conn, R)
    assert p.poll_once(R) == []
    assert gh.calls[-1][0] == "list_comments_since" and gh.calls[-1][3] == before.etag
    assert db.get_poll_state(conn, R) == before


def test_since_advances_to_newest_created_at(gh, conn):
    p = Poller(gh, conn, lambda: NOW)
    p.poll_once(R)
    gh.add_comment(R, 1, "bob", "x", created_at="2026-12-19T12:00:05Z")
    last = gh.add_comment(R, 1, "bob", "y", created_at="2026-12-19T12:00:09Z")
    p.poll_once(R)
    s = db.get_poll_state(conn, R)
    assert s.since == "2026-12-19T12:00:09Z" and s.last_id == last["id"]
    assert gh.calls[-1][2] == "2026-12-19T11:50:00Z"


def test_repos_are_independent(gh, conn):
    p = Poller(gh, conn, lambda: NOW)
    p.poll_once(R)
    p.poll_once("o/other")
    c = gh.add_comment(R, 1, "bob", "x", created_at="2026-12-19T12:00:05Z")
    assert p.poll_once("o/other") == []
    assert [x["id"] for x in p.poll_once(R)] == [c["id"]]
