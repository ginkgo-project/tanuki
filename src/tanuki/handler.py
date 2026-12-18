"""Turn a new comment into a queued job or a reply."""

from __future__ import annotations

import enum
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from tanuki import db
from tanuki.auth import is_maintainer
from tanuki.commands import parse_command
from tanuki.config import Config
from tanuki.github import GitHubError
from tanuki.render import REPLIES, help_text

log = logging.getLogger(__name__)


class Outcome(enum.Enum):
    IGNORED = "ignored"
    HELP = "help"
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    BUDGET = "budget"
    NOT_MAINTAINER = "not_maintainer"
    NOT_MAINTAINER_REPEAT = "not_maintainer_repeat"
    NOT_OPEN_PR = "not_open_pr"
    MISSED = "missed"


def _parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class CommandHandler:
    def __init__(self, gh, conn, cfg: Config, now: Callable[[], datetime]):
        self.gh = gh
        self.conn = conn
        self.cfg = cfg
        self.now = now

    def _reply(self, repo: str, pr: int, body: str) -> None:
        self.gh.create_issue_comment(repo, pr, body)

    def handle(self, repo: str, comment: dict) -> Outcome:
        user = comment.get("user") or {}
        if user.get("type") == "Bot":
            return Outcome.IGNORED
        cmd = parse_command(comment.get("body") or "", self.cfg.github.bot_login,
                            self.cfg.review.max_message_chars)
        if cmd is None:
            return Outcome.IGNORED
        login = user.get("login", "")
        pr = int(comment["issue_url"].rstrip("/").rsplit("/", 1)[1])

        if not is_maintainer(self.gh, login, comment.get("author_association", ""), self.cfg.auth):
            if db.reply_once(self.conn, repo, pr, login, "not_maintainer"):
                self._reply(repo, pr, REPLIES["not_maintainer"])
                return Outcome.NOT_MAINTAINER
            return Outcome.NOT_MAINTAINER_REPEAT

        max_age = timedelta(hours=self.cfg.github.missed_command_max_age_h)
        if self.now() - _parse_time(comment["created_at"]) > max_age:
            self._reply(repo, pr, REPLIES["missed"])
            return Outcome.MISSED

        if cmd.name != "review":
            self._reply(repo, pr, help_text(self.cfg.github.bot_login, self.cfg.review.model,
                                            db.queue_length(self.conn), self.cfg.review.tanuki_url))
            return Outcome.HELP

        pull = self.gh.get_pull(repo, pr)
        if pull is None or pull.get("state") != "open":
            self._reply(repo, pr, REPLIES["not_open_pr"])
            return Outcome.NOT_OPEN_PR

        if db.month_cost(self.conn, self.now()) >= self.cfg.review.monthly_budget_usd:
            self._reply(repo, pr, REPLIES["budget"])
            return Outcome.BUDGET

        if db.active_job_for_pr(self.conn, repo, pr) is not None:
            self._reply(repo, pr, REPLIES["in_progress"])
            return Outcome.IN_PROGRESS

        job_id = db.insert_job(self.conn, comment["id"], repo, pr, login, cmd.message,
                               cmd.truncated, comment["created_at"])
        if job_id is None:
            return Outcome.IGNORED
        try:
            reaction = self.gh.add_reaction(repo, comment["id"], "eyes")
            db.set_fields(self.conn, job_id, reaction_id=reaction)
        except GitHubError as e:
            log.warning("job %s: could not add the eyes reaction: %s", job_id, e)
        return Outcome.QUEUED
