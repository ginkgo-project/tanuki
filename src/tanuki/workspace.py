"""Prepare a review on the host: the pinned source tree (/src) and the job directory (/job)."""

from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from tanuki.config import Config, RulesConfig
from tanuki.findings import load_schema

log = logging.getLogger(__name__)

_REF = re.compile(r"[A-Za-z0-9._/-]+")


# A stalled git call must not hold a worker or the mirror lock forever.
_FETCH_TIMEOUT_S = 1800
_GIT_TIMEOUT_S = 600


class NoRulesError(Exception):
    pass


@dataclass(frozen=True)
class JobPaths:
    job_dir: Path
    src_dir: Path


@dataclass(frozen=True)
class Prepared:
    paths: JobPaths
    head_sha: str
    base_ref: str
    base_sha: str
    merge_base: str
    rules_ref: str
    rules_sha: str
    rules_fallback: bool
    diff_text: str
    reviewing_md: str


def _safe_member(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """tarfile's data filter, skipping (not failing on) members that would leave dest."""
    try:
        return tarfile.data_filter(member, dest)
    except tarfile.FilterError as e:
        log.warning("skipping archive member %s: %s", member.name, e)
        return None


class Mirror:
    """A bare clone of one repository, updated by fetch; safe for several workers."""

    def __init__(self, path: Path, url: str, token: Callable[[], str | None] = lambda: None):
        self.path = Path(path)
        self.url = url
        self.token = token

    def _env(self, token: str | None = None) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        # Give up on transfers slower than 1 kB/s for a minute.
        config = [("http.lowSpeedLimit", "1000"), ("http.lowSpeedTime", "60")]
        if token:
            # Through the environment, so the token is not on the command line.
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            config.append(("http.extraHeader", f"Authorization: Basic {basic}"))
        env["GIT_CONFIG_COUNT"] = str(len(config))
        for i, (key, value) in enumerate(config):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
        return env

    def _git(self, *args: str, token: str | None = None, text: bool = True,
             timeout: float | None = None) -> str | bytes:
        r = subprocess.run(["git", "--git-dir", str(self.path), *args], check=True,
                           capture_output=True, env=self._env(token),
                           timeout=_GIT_TIMEOUT_S if timeout is None else timeout)
        # Diffs and file names need not be UTF-8.
        return r.stdout.decode("utf-8", "replace") if text else r.stdout

    def _init(self) -> None:
        if (self.path / "HEAD").exists():
            return
        self.path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(self.path)], check=True,
                       capture_output=True, env=self._env())
        # Highest-priority attributes: the PR's .gitattributes cannot hide files from the archive.
        (self.path / "info").mkdir(exist_ok=True)
        (self.path / "info" / "attributes").write_text("* -export-ignore -export-subst\n")

    def fetch(self, refspecs: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(f"{self.path}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._init()
            self._git("fetch", "-q", "--no-tags", "--no-write-fetch-head", self.url, *refspecs,
                      token=self.token(), timeout=_FETCH_TIMEOUT_S)

    def rev_parse(self, ref: str) -> str:
        return self._git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    def has_path(self, sha: str, path: str) -> bool:
        r = subprocess.run(["git", "--git-dir", str(self.path), "cat-file", "-e", f"{sha}:{path}"],
                           capture_output=True, env=self._env())
        return r.returncode == 0

    def show(self, sha: str, path: str) -> bytes:
        return self._git("show", f"{sha}:{path}", text=False)

    def merge_base(self, a: str, b: str) -> str:
        return self._git("merge-base", a, b).strip()

    def diff(self, a: str, b: str) -> str:
        return self._git("-c", "core.quotePath=false", "diff", "-M", "--no-color", "--no-ext-diff",
                         "--no-textconv", a, b)

    def name_status(self, a: str, b: str) -> str:
        return self._git("-c", "core.quotePath=false", "diff", "-M", "--name-status", a, b)

    def archive_to(self, sha: str, dest: Path, paths: list[str] | None = None) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "--git-dir", str(self.path), "archive", "--format=tar", sha]
        if paths:
            cmd += ["--", *paths]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=self._env()) as proc:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                tar.extractall(dest, filter=_safe_member)
            err = proc.stderr.read()
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, stderr=err)


def _remove_path(root: Path, rel: str) -> None:
    """Delete root/rel without following symlinks anywhere on the way."""
    cur = root
    parts = Path(rel).parts
    for i, part in enumerate(parts):
        cur = cur / part
        if cur.is_symlink():
            cur.unlink()
            return
        if not cur.exists():
            return
        if i == len(parts) - 1:
            if cur.is_dir():
                remove_tree(cur)
            else:
                cur.unlink()


def _set_mode(root: Path, writable: bool) -> None:
    """chmod a tree, never through symlinks."""
    paths = [root]
    for dirpath, dirnames, filenames in os.walk(root):
        paths += [Path(dirpath) / n for n in dirnames + filenames]
    for p in paths:
        if p.is_symlink():
            continue
        st = p.lstat()
        if stat.S_ISDIR(st.st_mode):
            os.chmod(p, 0o755 if writable else 0o555)
        elif stat.S_ISREG(st.st_mode):
            mode = (st.st_mode & 0o111) | (0o644 if writable else 0o444)
            os.chmod(p, mode)


def make_read_only(root: Path) -> None:
    _set_mode(root, writable=False)


def remove_tree(root: Path) -> None:
    """Delete a tree made read-only by make_read_only."""
    root = Path(root)
    if root.is_symlink():
        root.unlink()
        return
    if not root.exists():
        return
    for dirpath, dirnames, _ in os.walk(root):
        for d in [dirpath, *(os.path.join(dirpath, n) for n in dirnames)]:
            if not os.path.islink(d):
                os.chmod(d, 0o755)
    shutil.rmtree(root)


def materialize_src(mirror: Mirror, head_sha: str, rules_sha: str, dest: Path,
                    replace_paths: Sequence[str]) -> None:
    """Head tree without .git; the agent files replaced by the rules commit's versions."""
    mirror.archive_to(head_sha, dest)
    replace_agent_files(mirror, rules_sha, dest, replace_paths)


def replace_agent_files(mirror: Mirror, rules_sha: str, dest: Path, replace_paths: Sequence[str]) -> None:
    for rel in replace_paths:
        _remove_path(dest, rel)
    present = [rel for rel in replace_paths if mirror.has_path(rules_sha, rel)]
    if present:
        mirror.archive_to(rules_sha, dest, present)


def render_prompt(repo: str, number: int) -> str:
    template = resources.files("tanuki").joinpath("prompts/review.txt").read_text()
    return template.replace("{number}", str(number)).replace("{repo}", repo)


def _changed_files(name_status: str) -> list[dict]:
    files = []
    for line in name_status.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            files.append({"status": parts[0], "path": parts[2], "old_path": parts[1]})
        elif len(parts) == 2:
            files.append({"status": parts[0], "path": parts[1]})
    return files


def _reduce(items: list[dict], time_key: str = "created_at") -> list[dict]:
    out = []
    for it in items:
        d = {"user": (it.get("user") or {}).get("login", ""), "body": it.get("body") or ""}
        for k in ("path", "line", "state"):
            if it.get(k) is not None:
                d[k] = it[k]
        d["created_at"] = it.get(time_key) or it.get("created_at") or ""
        out.append(d)
    return out


def write_job_dir(job_dir: Path, mirror: Mirror, rules_sha: str, rules: RulesConfig,
                  diff_text: str, pr_meta: dict, discussion: dict, request: str,
                  prompt: str) -> None:
    job_dir.mkdir(parents=True)
    for src_path, name in ((rules.reviewing, "REVIEWING.md"), (rules.review_skill, "review-skill.md"),
                           (rules.test_skill, "test-skill.md"), (rules.agents, "AGENTS.md")):
        if mirror.has_path(rules_sha, src_path):
            (job_dir / name).write_bytes(mirror.show(rules_sha, src_path))
    if mirror.has_path(rules_sha, rules.review_references):
        staging = job_dir / ".staging"
        mirror.archive_to(rules_sha, staging, [rules.review_references])
        refs = staging / rules.review_references
        if refs.is_dir() and not refs.is_symlink():
            refs.rename(job_dir / "references")
        remove_tree(staging)
    (job_dir / "pr.diff").write_text(diff_text)
    (job_dir / "pr.json").write_text(json.dumps(pr_meta, indent=2))
    (job_dir / "discussion.json").write_text(json.dumps(discussion, indent=2))
    (job_dir / "request.txt").write_text(request)
    (job_dir / "prompt.txt").write_text(prompt)
    (job_dir / "findings.schema.json").write_text(json.dumps(load_schema(), indent=2))
    make_read_only(job_dir)


def prepare_job(mirror: Mirror, gh, job, cfg: Config, work_root: Path, log_root: Path) -> Prepared:
    pull = gh.get_pull(job.repo, job.pr)
    if pull is None:
        raise RuntimeError(f"pull request {job.repo}#{job.pr} not found")
    base_ref = pull["base"]["ref"]
    fallback = cfg.rules.fallback_branch
    for ref in (base_ref, fallback):
        if not _REF.fullmatch(ref) or ".." in ref or ref.startswith("/"):
            raise ValueError(f"unexpected branch name {ref!r}")
    refspecs = [f"+refs/heads/{base_ref}:refs/heads/{base_ref}",
                f"+refs/pull/{job.pr}/head:refs/pull/{job.pr}/head"]
    if fallback != base_ref:
        refspecs.append(f"+refs/heads/{fallback}:refs/heads/{fallback}")
    mirror.fetch(refspecs)
    head_sha = mirror.rev_parse(f"refs/pull/{job.pr}/head")
    base_sha = mirror.rev_parse(f"refs/heads/{base_ref}")

    if mirror.has_path(base_sha, cfg.rules.reviewing):
        rules_ref, rules_sha, rules_fallback = base_ref, base_sha, False
    else:
        fallback_sha = mirror.rev_parse(f"refs/heads/{fallback}")
        if not mirror.has_path(fallback_sha, cfg.rules.reviewing):
            raise NoRulesError(f"no {cfg.rules.reviewing} on {base_ref} or {fallback}")
        rules_ref, rules_sha, rules_fallback = fallback, fallback_sha, True

    merge_base = mirror.merge_base(base_sha, head_sha)
    diff_text = mirror.diff(merge_base, head_sha)
    reviewing_md = mirror.show(rules_sha, cfg.rules.reviewing).decode("utf-8", "replace")

    src_dir = Path(work_root) / str(job.id) / "src"
    job_dir = Path(log_root) / str(job.id) / "job"
    for d in (src_dir, job_dir):
        remove_tree(d)
    materialize_src(mirror, head_sha, rules_sha, src_dir, cfg.rules.replace_in_src)
    make_read_only(src_dir)

    pr_meta = {
        "number": job.pr,
        "title": pull.get("title") or "",
        "body": pull.get("body") or "",
        "author": (pull.get("user") or {}).get("login", ""),
        "base": base_ref,
        "head_sha": head_sha,
        "draft": bool(pull.get("draft")),
        "labels": [lbl.get("name", "") for lbl in pull.get("labels") or []],
        "changed_files": _changed_files(mirror.name_status(merge_base, head_sha)),
    }
    discussion = {
        "reviews": _reduce(gh.list_reviews(job.repo, job.pr), "submitted_at"),
        "review_comments": _reduce(gh.list_review_comments(job.repo, job.pr)),
        "comments": _reduce(gh.list_issue_comments(job.repo, job.pr)),
    }
    write_job_dir(job_dir, mirror, rules_sha, cfg.rules, diff_text, pr_meta, discussion,
                  job.message, render_prompt(job.repo, job.pr))
    return Prepared(JobPaths(job_dir, src_dir), head_sha, base_ref, base_sha, merge_base,
                    rules_ref, rules_sha, rules_fallback, diff_text, reviewing_md)
