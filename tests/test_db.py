import threading
from datetime import datetime, timezone

import pytest

from tanuki import db


@pytest.fixture
def path(tmp_path):
    return tmp_path / "tanuki.db"


@pytest.fixture
def conn(path):
    c = db.connect(path)
    yield c
    c.close()


def add(conn, comment_id=1, pr=5, created_at="2026-12-19T10:00:00Z"):
    return db.insert_job(conn, comment_id, "o/r", pr, "alice", "msg", False, created_at)


def test_insert_and_get(conn):
    job_id = add(conn)
    job = db.get_job(conn, job_id)
    assert (job.comment_id, job.repo, job.pr, job.requester, job.state) == (1, "o/r", 5, "alice", "queued")
    assert job.message == "msg" and job.message_truncated is False and job.cost_usd is None


def test_duplicate_comment_rejected(conn):
    assert add(conn) is not None
    assert add(conn) is None


def test_one_active_job_per_pr(conn):
    job_id = add(conn)
    assert db.active_job_for_pr(conn, "o/r", 5) == job_id
    assert db.active_job_for_pr(conn, "o/r", 6) is None
    db.set_fields(conn, job_id, state="posted")
    assert db.active_job_for_pr(conn, "o/r", 5) is None


def test_claim_next_is_fifo_and_exclusive(path, conn):
    first = add(conn, comment_id=1)
    add(conn, comment_id=2)
    assert db.claim_next(conn).id == first
    db.set_fields(conn, first, state="posted")

    results = []
    def claim():
        c = db.connect(path)
        results.append(db.claim_next(c))
        c.close()
    threads = [threading.Thread(target=claim) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    claimed = [j for j in results if j is not None]
    assert len(claimed) == 1 and claimed[0].comment_id == 2 and claimed[0].state == "preparing"


def test_requeue_interrupted(conn):
    ids = {s: add(conn, comment_id=i, pr=i) for i, s in enumerate(["preparing", "running", "validating", "posted", "failed"])}
    for s, job_id in ids.items():
        db.set_fields(conn, job_id, state=s)
    assert sorted(db.requeue_interrupted(conn)) == sorted([ids["preparing"], ids["running"], ids["validating"]])
    assert db.get_job(conn, ids["posted"]).state == "posted"
    assert db.queue_length(conn) == 3


def test_set_fields_rejects_unknown_column_and_state(conn):
    job_id = add(conn)
    with pytest.raises(ValueError):
        db.set_fields(conn, job_id, nonsense=1)
    with pytest.raises(ValueError):
        db.set_fields(conn, job_id, state="done")


def test_month_cost_only_current_month(conn):
    for i, (created, cost) in enumerate([("2026-11-30T23:59:59Z", 5.0), ("2026-12-01T00:00:00Z", 1.5),
                                         ("2026-12-31T23:59:59Z", 2.0), ("2027-01-01T00:00:00Z", 9.0)]):
        db.set_fields(conn, add(conn, comment_id=i, pr=i, created_at=created), cost_usd=cost)
    add(conn, comment_id=99, pr=99, created_at="2026-12-10T00:00:00Z")  # no cost yet
    assert db.month_cost(conn, datetime(2026, 12, 19, tzinfo=timezone.utc)) == pytest.approx(3.5)


def test_poll_state_roundtrip(conn):
    assert db.get_poll_state(conn, "o/r") is None
    s = db.PollState("o/r", "2026-12-19T10:00:00Z", 42, 'W/"abc"')
    db.save_poll_state(conn, s)
    assert db.get_poll_state(conn, "o/r") == s
    db.save_poll_state(conn, db.PollState("o/r", None, 43, None))
    assert db.get_poll_state(conn, "o/r") == db.PollState("o/r", None, 43, None)


def test_reply_once(conn):
    assert db.reply_once(conn, "o/r", 5, "bob", "not_maintainer") is True
    assert db.reply_once(conn, "o/r", 5, "bob", "not_maintainer") is False
    assert db.reply_once(conn, "o/r", 5, "bob", "missed") is True


def test_reopen_keeps_data(path):
    c = db.connect(path)
    add(c)
    c.close()
    c = db.connect(path)
    assert db.queue_length(c) == 1
    c.close()


def test_claim_job_specific(conn):
    first = add(conn, comment_id=1)
    second = add(conn, comment_id=2, pr=6)
    assert db.claim_job(conn, second).id == second
    assert db.claim_job(conn, second) is None
    assert db.claim_next(conn).id == first


def test_claims_count_attempts(conn):
    add(conn, comment_id=1)
    assert db.claim_next(conn).attempts == 1
    db.requeue_interrupted(conn)
    assert db.claim_next(conn).attempts == 2
    other = add(conn, comment_id=2, pr=9)
    assert db.claim_job(conn, other).attempts == 1


def test_migration_adds_attempts_to_old_database(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(db._MIGRATIONS[0])
    old.execute("INSERT INTO jobs (comment_id, repo, pr, requester, message, message_truncated, state,"
                " created_at) VALUES (1, 'o/r', 1, 'a', '', 0, 'queued', 't')")
    old.execute("PRAGMA user_version = 1")
    old.commit()
    old.close()
    c = db.connect(path)
    assert db.get_job(c, 1).attempts == 0 and db.claim_next(c).attempts == 1
    c.close()
