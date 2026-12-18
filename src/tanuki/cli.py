"""tanuki serve | review-pr | eval"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from tanuki import db
from tanuki import eval as tev
from tanuki.config import Config, ConfigError, load_config
from tanuki.github import GitHubApp
from tanuki.proxy.client import ProxyAdmin
from tanuki.runner import run_review
from tanuki.service import Service
from tanuki.worker import Deps, run_job
from tanuki.workspace import Mirror


def build_deps(cfg: Config) -> Deps:
    gh = GitHubApp(cfg.github.app_id, cfg.github.private_key_path.read_text(), cfg.github.api_url)
    mirrors: dict[str, Mirror] = {}

    def mirror_for(repo: str) -> Mirror:
        if repo not in mirrors:
            owner, name = repo.split("/")
            mirrors[repo] = Mirror(cfg.state_dir / "mirror" / owner / f"{name}.git",
                                   f"https://github.com/{repo}.git",
                                   token=lambda: gh.installation_token(repo))
        return mirrors[repo]

    proxy = ProxyAdmin(cfg.proxy.admin_url, cfg.proxy.admin_token_path.read_text().strip())
    return Deps(gh, db.connect(cfg.state_dir / "tanuki.db"), cfg, mirror_for, proxy, run_review,
                lambda: datetime.now(timezone.utc))


def _serve(cfg: Config) -> int:
    deps = build_deps(cfg)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    logging.getLogger(__name__).info("serving %s", ", ".join(cfg.github.repos))
    Service(cfg, deps).run(stop)
    return 0


def _review_pr(cfg: Config, args) -> int:
    if args.repo not in cfg.github.repos:
        print(f"{args.repo} is not in github.repos", file=sys.stderr)
        return 2
    deps = build_deps(cfg)
    conn = deps.conn
    message = args.message or ""
    limit = cfg.review.max_message_chars
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    job_id = db.insert_job(conn, -time.time_ns(), args.repo, args.pr, "", message[:limit],
                           len(message) > limit, created)
    job = db.claim_job(conn, job_id)
    if job is None:
        print(f"job {job_id} was taken by the running service", file=sys.stderr)
        return 1
    state = run_job(job, deps, post=args.post)
    job = db.get_job(conn, job_id)
    if state != "posted":
        print(f"job {job_id} failed: {job.error}", file=sys.stderr)
        return 1
    if args.post:
        print(job.review_url or "")
    else:
        print((cfg.state_dir / "jobs" / str(job_id) / "payload.json").read_text())
    return 0


def _eval(cfg: Config, args) -> int:
    cases = tev.load_cases(args.cases) if args.cases.is_dir() else []
    if args.only:
        cases = [c for c in cases if c.name in args.only]
    if not cases:
        print(f"no cases to run in {args.cases}", file=sys.stderr)
        return 2
    deps = build_deps(cfg)
    mirror = deps.mirror_for(cfg.github.repos[0])
    ref = args.rules_ref
    mirror.fetch([f"+refs/heads/{ref}:refs/heads/{ref}"])
    rules_sha = mirror.rev_parse(f"refs/heads/{ref}")
    if not mirror.has_path(rules_sha, cfg.rules.reviewing):
        print(f"no {cfg.rules.reviewing} on {ref}", file=sys.stderr)
        return 2
    scores = tev.run_eval(cfg, cases, mirror, rules_sha, deps.proxy)
    text = tev.report(scores)
    if args.out:
        args.out.write_text(text)
    print(text, end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tanuki")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve", help="poll for commands and run reviews")
    s.add_argument("--config", type=Path, required=True)
    r = sub.add_parser("review-pr", help="review one pull request now")
    r.add_argument("--config", type=Path, required=True)
    r.add_argument("--repo", required=True)
    r.add_argument("--pr", type=int, required=True)
    r.add_argument("--message", default="")
    r.add_argument("--post", action="store_true", help="post the review (default: print it)")
    e = sub.add_parser("eval", help="run the evaluation cases and print the scores")
    e.add_argument("--config", type=Path, required=True)
    e.add_argument("--cases", type=Path, required=True)
    e.add_argument("--rules-ref", required=True, help="branch whose agent files to use")
    e.add_argument("--only", action="append", help="run only this case (repeatable)")
    e.add_argument("--out", type=Path, help="also write the report here")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stderr)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return 2
    if args.command == "serve":
        return _serve(cfg)
    if args.command == "eval":
        return _eval(cfg, args)
    return _review_pr(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
