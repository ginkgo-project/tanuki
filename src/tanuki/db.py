"""SQLite state: jobs, poll cursors and one-time replies. One connection per thread."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

JOB_STATES = ("queued", "preparing", "running", "validating", "posted", "failed")
_ACTIVE = ("queued", "preparing", "running", "validating")
_INTERRUPTED = ("preparing", "running", "validating")

_MIGRATIONS = [
    """
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        comment_id INTEGER NOT NULL UNIQUE,
        repo TEXT NOT NULL,
        pr INTEGER NOT NULL,
        requester TEXT NOT NULL,
        message TEXT NOT NULL,
        message_truncated INTEGER NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        head_sha TEXT,
        base_ref TEXT,
        base_sha TEXT,
        rules_ref TEXT,
        rules_sha TEXT,
        reaction_id INTEGER,
        cost_usd REAL,
        input_tokens INTEGER,
        output_tokens INTEGER,
        review_url TEXT,
        error TEXT
    );
    CREATE INDEX jobs_state ON jobs(state, id);
    CREATE INDEX jobs_pr ON jobs(repo, pr, state);
    CREATE INDEX jobs_created ON jobs(created_at);
    CREATE TABLE poll_state (
        repo TEXT PRIMARY KEY,
        since TEXT,
        last_id INTEGER NOT NULL,
        etag TEXT
    );
    CREATE TABLE replies (
        repo TEXT NOT NULL,
        pr INTEGER NOT NULL,
        user TEXT NOT NULL,
        kind TEXT NOT NULL,
        PRIMARY KEY (repo, pr, user, kind)
    );
    """,
    # Claims of a job; a job that keeps getting interrupted stops being retried.
    """
    ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    """,
]


@dataclass(frozen=True)
class Job:
    id: int
    comment_id: int
    repo: str
    pr: int
    requester: str
    message: str
    message_truncated: bool
    state: str
    created_at: str
    head_sha: str | None
    base_ref: str | None
    base_sha: str | None
    rules_ref: str | None
    rules_sha: str | None
    reaction_id: int | None
    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    review_url: str | None
    error: str | None
    attempts: int = 0


_COLUMNS = tuple(f.name for f in fields(Job))
_SETTABLE = frozenset(_COLUMNS) - {"id", "comment_id"}


@dataclass(frozen=True)
class PollState:
    repo: str
    since: str | None
    last_id: int
    etag: str | None


def connect(path: Path) -> sqlite3.Connection:
    """Open (and migrate) the database; autocommit, WAL, rows by name."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for i, script in enumerate(_MIGRATIONS[version:], start=version + 1):
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Another process may have migrated while this one waited for the lock.
            if conn.execute("PRAGMA user_version").fetchone()[0] < i:
                for statement in script.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {i}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return conn


def _job(row: sqlite3.Row) -> Job:
    values = dict(row)
    values["message_truncated"] = bool(values["message_truncated"])
    return Job(**values)


def insert_job(conn, comment_id: int, repo: str, pr: int, requester: str, message: str,
               message_truncated: bool, created_at: str) -> int | None:
    cur = conn.execute(
        "INSERT INTO jobs (comment_id, repo, pr, requester, message, message_truncated, state, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'queued', ?) ON CONFLICT(comment_id) DO NOTHING",
        (comment_id, repo, pr, requester, message, int(message_truncated), created_at),
    )
    return cur.lastrowid if cur.rowcount == 1 else None


def get_job(conn, job_id: int) -> Job:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise KeyError(job_id)
    return _job(row)


def active_job_for_pr(conn, repo: str, pr: int) -> int | None:
    row = conn.execute(
        f"SELECT id FROM jobs WHERE repo = ? AND pr = ? AND state IN ({','.join('?' * len(_ACTIVE))})"
        " ORDER BY id LIMIT 1",
        (repo, pr, *_ACTIVE),
    ).fetchone()
    return row["id"] if row else None


def claim_next(conn) -> Job | None:
    """Move the oldest queued job to 'preparing' and return it; atomic across connections."""
    row = conn.execute(
        "UPDATE jobs SET state = 'preparing', attempts = attempts + 1"
        " WHERE id = (SELECT id FROM jobs WHERE state = 'queued' ORDER BY id LIMIT 1)"
        " AND state = 'queued' RETURNING *"
    ).fetchall()  # read to the end so the write transaction ends here
    return _job(row[0]) if row else None


def set_fields(conn, job_id: int, **values) -> None:
    unknown = set(values) - _SETTABLE
    if unknown:
        raise ValueError(f"unknown job fields: {sorted(unknown)}")
    if "state" in values and values["state"] not in JOB_STATES:
        raise ValueError(f"unknown job state: {values['state']!r}")
    if "message_truncated" in values:
        values["message_truncated"] = int(values["message_truncated"])
    assignments = ", ".join(f"{k} = ?" for k in values)
    conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", (*values.values(), job_id))


def requeue_interrupted(conn) -> list[int]:
    rows = conn.execute(
        f"UPDATE jobs SET state = 'queued' WHERE state IN ({','.join('?' * len(_INTERRUPTED))})"
        " RETURNING id",
        _INTERRUPTED,
    ).fetchall()
    return [r["id"] for r in rows]


def queue_length(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0]


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def month_cost(conn, now: datetime) -> float:
    """Cost of jobs created in now's UTC calendar month."""
    now = now.astimezone(timezone.utc)
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
    row = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM jobs WHERE created_at >= ? AND created_at < ?",
        (_iso(start), _iso(end)),
    ).fetchone()
    return float(row[0])


def get_poll_state(conn, repo: str) -> PollState | None:
    row = conn.execute("SELECT * FROM poll_state WHERE repo = ?", (repo,)).fetchone()
    return PollState(**dict(row)) if row else None


def save_poll_state(conn, state: PollState) -> None:
    conn.execute(
        "INSERT INTO poll_state (repo, since, last_id, etag) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(repo) DO UPDATE SET since = excluded.since, last_id = excluded.last_id,"
        " etag = excluded.etag",
        (state.repo, state.since, state.last_id, state.etag),
    )


def reply_once(conn, repo: str, pr: int, user: str, kind: str) -> bool:
    """Record a reply; True only the first time for this (repo, pr, user, kind)."""
    cur = conn.execute(
        "INSERT INTO replies (repo, pr, user, kind) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
        (repo, pr, user, kind),
    )
    return cur.rowcount == 1


def claim_job(conn, job_id: int) -> Job | None:
    """Move one specific queued job to 'preparing' (for review-pr); None if already taken."""
    rows = conn.execute(
        "UPDATE jobs SET state = 'preparing', attempts = attempts + 1"
        " WHERE id = ? AND state = 'queued' RETURNING *",
        (job_id,),
    ).fetchall()
    return _job(rows[0]) if rows else None
