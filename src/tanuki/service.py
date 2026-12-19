"""The long-running service: poll for commands, run review workers, clean up old logs."""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import datetime, timedelta

from tanuki import db
from tanuki.config import Config
from tanuki.handler import CommandHandler
from tanuki.poller import Poller
from tanuki.worker import Deps, run_job
from tanuki.workspace import remove_tree

log = logging.getLogger(__name__)

_HANDLE_ATTEMPTS = 3
_CLEANUP_EVERY = timedelta(days=1)
_FINISHED = ("posted", "failed")


class Service:
    def __init__(self, cfg: Config, deps: Deps):
        self.cfg = cfg
        self.deps = deps
        self.db_path = cfg.state_dir / "tanuki.db"

    def _worker(self, stop: threading.Event) -> None:
        conn = db.connect(self.db_path)
        deps = replace(self.deps, conn=conn, stop=stop)
        try:
            while not stop.is_set():
                try:
                    job = db.claim_next(conn)
                except Exception:
                    log.exception("claiming a job failed")
                    stop.wait(5)
                    continue
                if job is None:
                    stop.wait(1)
                    continue
                log.info("job %s: %s#%s started", job.id, job.repo, job.pr)
                try:
                    state = run_job(job, deps)
                except Exception:
                    # run_job's own failure handling failed (disk full, database locked):
                    # keep the worker alive; the job is requeued at the next start.
                    log.exception("job %s: worker error", job.id)
                    stop.wait(5)
                    continue
                log.info("job %s: %s", job.id, state)
        finally:
            conn.close()

    def _handle(self, handler: CommandHandler, repo: str, comment: dict, attempt: int,
                retry: list) -> None:
        try:
            outcome = handler.handle(repo, comment)
            if outcome.value != "ignored":
                log.info("comment %s on %s: %s", comment.get("id"), repo, outcome.value)
        except Exception:
            # The poll cursor has already moved past this comment: retry it on the next polls.
            if attempt + 1 < _HANDLE_ATTEMPTS:
                log.warning("comment %s on %s: handling failed, will retry", comment.get("id"), repo,
                            exc_info=True)
                retry.append((repo, comment, attempt + 1))
            else:
                log.exception("comment %s on %s: handling failed %d times, dropped",
                              comment.get("id"), repo, _HANDLE_ATTEMPTS)

    def run(self, stop: threading.Event) -> None:
        conn = db.connect(self.db_path)
        requeued = db.requeue_interrupted(conn)
        if requeued:
            log.info("requeued interrupted jobs %s", requeued)
        workers = [threading.Thread(target=self._worker, args=(stop,), name=f"worker-{i}")
                   for i in range(self.cfg.review.concurrency)]
        for t in workers:
            t.start()
        poller = Poller(self.deps.gh, conn, self.deps.now)
        handler = CommandHandler(self.deps.gh, conn, self.cfg, self.deps.now)
        pending: list[tuple[str, dict, int]] = []
        last_cleanup: datetime | None = None
        try:
            while not stop.is_set():
                now = self.deps.now()
                if last_cleanup is None or now - last_cleanup >= _CLEANUP_EVERY:
                    try:
                        removed = self.cleanup_logs(now)
                        if removed:
                            log.info("cleanup removed %d directories", removed)
                    except Exception:
                        log.exception("cleanup failed")
                    last_cleanup = now
                retry, pending = pending, []
                for repo, comment, attempt in retry:
                    self._handle(handler, repo, comment, attempt, pending)
                for repo in self.cfg.github.repos:
                    try:
                        comments = poller.poll_once(repo)
                    except Exception:
                        log.warning("polling %s failed", repo, exc_info=True)
                        continue
                    for comment in comments:
                        self._handle(handler, repo, comment, 0, pending)
                stop.wait(self.cfg.github.poll_interval_s)
        finally:
            stop.set()
            for t in workers:
                t.join()
            conn.close()

    def cleanup_logs(self, now: datetime) -> int:
        """Remove job logs older than the retention, and work trees of finished jobs."""
        removed = 0
        cutoff = (now - timedelta(days=self.cfg.log_retention_days)).timestamp()
        jobs_dir = self.cfg.state_dir / "jobs"
        if jobs_dir.is_dir():
            for d in jobs_dir.iterdir():
                if d.is_dir() and not d.is_symlink() and d.stat().st_mtime < cutoff:
                    remove_tree(d)
                    removed += 1
        work_dir = self.cfg.state_dir / "work"
        if work_dir.is_dir():
            conn = db.connect(self.db_path)
            try:
                for d in work_dir.iterdir():
                    state = None
                    if d.name.isdigit():
                        row = conn.execute("SELECT state FROM jobs WHERE id = ?",
                                           (int(d.name),)).fetchone()
                        state = row["state"] if row else None
                    if state is None or state in _FINISHED:
                        remove_tree(d)
                        removed += 1
            finally:
                conn.close()
        return removed
