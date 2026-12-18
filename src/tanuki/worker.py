"""One review job, from the queued comment to the posted review."""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from tanuki import db
from tanuki.config import Config
from tanuki.diffmap import parse_diff
from tanuki.findings import FindingsError, parse_findings, plan_review, rule_ids
from tanuki.github import GitHubError, Unprocessable
from tanuki.render import (ReviewMeta, ReviewPayload, failure_reply, marker, render_all_in_body,
                           render_review)
from tanuki.runner import AgentResult
from tanuki.workspace import Mirror, NoRulesError, Prepared, prepare_job, remove_tree

log = logging.getLogger(__name__)


@dataclass
class Deps:
    gh: object
    conn: sqlite3.Connection
    cfg: Config
    mirror_for: Callable[[str], Mirror]
    proxy: object
    run_review: Callable[..., AgentResult]
    now: Callable[[], datetime]


class JobFailed(Exception):
    """A failure with a reason meant for the PR conversation."""


def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, default=str))


def _is_ours(review: dict, job_id: int) -> bool:
    body = (review.get("body") or "").rstrip()
    return bool(body) and body.splitlines()[-1] == marker(job_id)


def _find_posted(gh, job) -> str | None:
    for review in gh.list_reviews(job.repo, job.pr):
        if _is_ours(review, job.id):
            return review.get("html_url") or ""
    return None


def _react(deps: Deps, job, content: str) -> None:
    """Swap the 👀 reaction for the final one; reactions are best effort."""
    if job.comment_id < 0:
        return
    try:
        if job.reaction_id:
            deps.gh.delete_reaction(job.repo, job.comment_id, job.reaction_id)
        deps.gh.add_reaction(job.repo, job.comment_id, content)
    except GitHubError as e:
        log.warning("job %s: reaction failed: %s", job.id, e)


def _post(deps: Deps, job, prepared: Prepared, payload: ReviewPayload, fallback: ReviewPayload) -> str:
    gh = deps.gh
    existing = _find_posted(gh, job)
    if existing is not None:
        log.info("job %s: review already posted", job.id)
        return existing
    for attempt in (payload, fallback):
        try:
            return gh.create_review(job.repo, job.pr, prepared.head_sha, attempt.body,
                                    attempt.comments).get("html_url", "")
        except Unprocessable as e:
            log.warning("job %s: GitHub rejected the review (%s)", job.id, e)
            if attempt is fallback:
                raise JobFailed("GitHub rejected the review") from None
        except GitHubError as e:
            # The review may have been stored before the error: look before giving up.
            found = _find_posted(gh, job)
            if found is not None:
                return found
            raise JobFailed(f"GitHub error {e.status}") from None
    raise AssertionError("unreachable")


def _review(deps: Deps, job, logs: Path, post: bool) -> str:
    cfg, conn = deps.cfg, deps.conn
    prepared = prepare_job(deps.mirror_for(job.repo), deps.gh, job, cfg,
                           cfg.state_dir / "work", cfg.state_dir / "jobs")
    db.set_fields(conn, job.id, head_sha=prepared.head_sha, base_ref=prepared.base_ref,
                  base_sha=prepared.base_sha, rules_ref=prepared.rules_ref, rules_sha=prepared.rules_sha)

    db.set_fields(conn, job.id, state="running")
    budget = cfg.review.budget_per_review_usd
    token = secrets.token_urlsafe(32)
    deps.proxy.register(token, job.id, budget, [cfg.review.model, *cfg.proxy.extra_models])
    try:
        result = deps.run_review(prepared.paths, cfg, token, f"tanuki-job-{job.id}",
                                 logs / "transcript.jsonl")
    finally:
        usage = deps.proxy.unregister(token)
        db.set_fields(conn, job.id, cost_usd=usage.cost_usd, input_tokens=usage.input_tokens,
                      output_tokens=usage.output_tokens)
        _write_json(logs / "usage.json", asdict(usage))
    _write_json(logs / "usage.json", {**asdict(usage), "cli_cost_usd": result.cost_usd,
                                      "exit_code": result.exit_code, "timed_out": result.timed_out})

    db.set_fields(conn, job.id, state="validating")
    if result.timed_out:
        raise JobFailed("timed out")
    if result.structured is None:
        spent = max(usage.cost_usd, result.cost_usd or 0.0)
        raise JobFailed("over budget" if spent >= budget else "malformed output")
    _write_json(logs / "findings.json", result.structured)
    try:
        findings = parse_findings(result.structured)
    except FindingsError as e:
        log.warning("job %s: %s", job.id, e)
        raise JobFailed("malformed output") from None
    plan = plan_review(findings, parse_diff(prepared.diff_text), rule_ids(prepared.reviewing_md),
                       cfg.review.max_inline_comments)
    meta = ReviewMeta(job.id, job.repo, prepared.head_sha, job.requester, cfg.review.model,
                      prepared.rules_ref, prepared.rules_sha, job.message, job.message_truncated,
                      prepared.rules_fallback, cfg.review.tanuki_url)
    prefixes = cfg.review.allowed_link_prefixes
    payload = render_review(plan, meta, prefixes)
    _write_json(logs / "payload.json", asdict(payload))
    if not post:
        return ""
    fallback = render_all_in_body(plan, meta, prefixes)
    return _post(deps, job, prepared, payload, fallback)


def run_job(job: db.Job, deps: Deps, post: bool = True) -> str:
    """Run a claimed job to 'posted' or 'failed'; never raises."""
    cfg, conn = deps.cfg, deps.conn
    logs = cfg.state_dir / "jobs" / str(job.id)
    logs.mkdir(parents=True, exist_ok=True)
    reason = None
    try:
        url = _review(deps, job, logs, post)
        db.set_fields(conn, job.id, state="posted", review_url=url or None, error=None)
        _react(deps, job, "rocket")
        return "posted"
    except JobFailed as e:
        reason = str(e)
        (logs / "error.txt").write_text(reason + "\n")
    except NoRulesError as e:
        reason = "no review rules on the target branch or develop"
        (logs / "error.txt").write_text(f"{reason}\n{e}\n")
    except Exception:
        reason = "internal error"
        (logs / "error.txt").write_text(f"{reason}\n{traceback.format_exc()}")
        log.exception("job %s: internal error", job.id)
    finally:
        remove_tree(cfg.state_dir / "work" / str(job.id))
    db.set_fields(conn, job.id, state="failed", error=reason)
    _react(deps, job, "confused")
    if job.comment_id >= 0:
        try:
            deps.gh.create_issue_comment(job.repo, job.pr, failure_reply(reason, job.id))
        except GitHubError as e:
            log.warning("job %s: could not post the failure reply: %s", job.id, e)
    return "failed"
