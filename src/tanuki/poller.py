"""Poll a repository's issue comments for new ones (no inbound connection needed)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from tanuki import db

# On the first poll `since` starts a little before now: listing without it would
# return the whole history on every poll until a new comment arrives.
_FIRST_SINCE_MARGIN = timedelta(minutes=10)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Poller:
    def __init__(self, gh, conn, now: Callable[[], datetime]):
        self.gh = gh
        self.conn = conn
        self.now = now

    def poll_once(self, repo: str) -> list[dict]:
        """New comments since the last poll, oldest first; history is never returned."""
        state = db.get_poll_state(self.conn, repo)
        if state is None:
            newest = self.gh.newest_comment_id(repo)
            db.save_poll_state(self.conn, db.PollState(
                repo, _iso(self.now() - _FIRST_SINCE_MARGIN), newest, None))
            return []
        page = self.gh.list_comments_since(repo, state.since, state.etag)
        if page.not_modified:
            return []
        # `since` filters on updated_at, so edited old comments come back: the ID filter drops them.
        new = sorted((c for c in page.comments if c["id"] > state.last_id), key=lambda c: c["id"])
        since = max((c["created_at"] for c in new), default=state.since)
        last_id = max([state.last_id, *(c["id"] for c in new)])
        db.save_poll_state(self.conn, db.PollState(repo, since, last_id, page.etag))
        return new
