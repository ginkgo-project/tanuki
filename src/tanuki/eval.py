"""Evaluation cases: run the reviewer on known changes and score what it finds."""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from tanuki.config import Config
from tanuki.diffmap import parse_diff
from tanuki.findings import Findings, FindingsError, parse_findings
from tanuki.runner import run_review
from tanuki.workspace import JobPaths, Mirror, make_read_only, remove_tree, render_prompt, \
    replace_agent_files, write_job_dir


@dataclass(frozen=True)
class Case:
    name: str
    base: str
    diff: str
    expected: dict | None


@dataclass
class CaseScore:
    name: str
    kind: Literal["rule", "control"]
    passed: bool | None
    findings: int
    critical_important: int
    matching_rule_ids: list[str] = field(default_factory=list)
    error: str | None = None
    cost_usd: float = 0.0


def load_cases(cases_dir: Path) -> list[Case]:
    cases = []
    for d in sorted(Path(cases_dir).iterdir()):
        if not d.is_dir():
            continue
        exp = d / "expected.json"
        cases.append(Case(d.name, (d / "base").read_text().strip(), (d / "change.diff").read_text(),
                          json.loads(exp.read_text()) if exp.exists() else None))
    return cases


def _text(f) -> str:
    # What the text scorer matched: the heading (path, line, rule), the body and the fix.
    text = f"{f.path}:{f.line} [{f.rule}]\n{f.body}\n{f.fix}\n{f.suggestion or ''}"
    return text.replace("**", "").replace("`", "")


def score(case: Case, findings: Findings | None) -> CaseScore:
    """Port of eval_case.py: a rule case passes on a critical or important finding in an
    expected file whose text matches the expected words."""
    items = findings.findings if findings else []
    serious = [f for f in items if f.severity in ("critical", "important")]
    if case.expected is None:
        return CaseScore(case.name, "control", None, len(items), len(serious))
    files = case.expected["files"]
    words = re.compile(case.expected["words"], re.I)
    hits = [f for f in serious
            if any(f.path.endswith(x) or x in f.path for x in files) and words.search(_text(f))]
    return CaseScore(case.name, "rule", bool(hits), len(items), len(serious),
                     sorted({f.rule for f in hits}))


def report(scores: list[CaseScore]) -> str:
    lines = ["| case | kind | result | findings | critical or important | matching rules |",
             "|---|---|---|---|---|---|"]
    for s in scores:
        result = "-" if s.passed is None else ("PASS" if s.passed else "FAIL")
        lines.append(f"| {s.name} | {s.kind} | {result} | {s.findings} | {s.critical_important} "
                     f"| {', '.join(s.matching_rule_ids)} |")
    rule = [s for s in scores if s.kind == "rule"]
    control = [s for s in scores if s.kind == "control"]
    lines += ["", f"Rule cases passed: {sum(bool(s.passed) for s in rule)} of {len(rule)}.",
              f"Control cases: {sum(s.findings for s in control)} findings, "
              f"{sum(s.critical_important for s in control)} critical or important, "
              f"on {len(control)} cases.",
              f"Cost: ${sum(s.cost_usd for s in scores):.2f}."]
    errors = [s for s in scores if s.error]
    if errors:
        lines += ["", "Errors:"] + [f"- {s.name}: {s.error}" for s in errors]
    return "\n".join(lines) + "\n"


def ensure_commits(mirror: Mirror, shas: list[str]) -> None:
    missing = []
    for sha in dict.fromkeys(shas):
        try:
            mirror.rev_parse(f"{sha}^{{commit}}")
        except subprocess.CalledProcessError:
            missing.append(sha)
    if missing:
        mirror.fetch([f"+{sha}:refs/tanuki-eval/{sha}" for sha in missing])


def _apply(diff: str, dest: Path) -> None:
    # The ceiling keeps git from treating an enclosing repository as the target.
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(dest.parent)}
    r = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=dest, input=diff.encode(),
                       capture_output=True, env=env)
    if r.returncode:
        raise ValueError(f"the diff does not apply: {r.stderr.decode(errors='replace').strip()}")


def _pr_meta(case: Case) -> dict:
    files = [{"status": {"added": "A", "deleted": "D", "renamed": "R"}.get(f.status, "M"), "path": f.path}
             for f in parse_diff(case.diff).values()]
    return {"number": 0, "title": case.name, "body": "", "author": "", "base": "develop",
            "head_sha": "", "draft": False, "labels": [], "changed_files": files}


def _run_case(cfg: Config, case: Case, mirror: Mirror, rules_sha: str, proxy, out: Path,
              job_id: int) -> CaseScore:
    kind = "control" if case.expected is None else "rule"
    failed = CaseScore(case.name, kind, None if kind == "control" else False, 0, 0)
    work = cfg.state_dir / "work" / f"eval-{case.name}"
    logs = out / case.name
    remove_tree(work)
    remove_tree(logs)
    logs.mkdir(parents=True)
    try:
        src = work / "src"
        mirror.archive_to(case.base, src)
        _apply(case.diff, src)
        replace_agent_files(mirror, rules_sha, src, cfg.rules.replace_in_src)
        make_read_only(src)
        job_dir = logs / "job"
        write_job_dir(job_dir, mirror, rules_sha, cfg.rules, case.diff, _pr_meta(case),
                      {"reviews": [], "review_comments": [], "comments": []}, "",
                      render_prompt(cfg.github.repos[0], 0))
        token = secrets.token_urlsafe(32)
        proxy.register(token, job_id, cfg.review.budget_per_review_usd,
                       [cfg.review.model, *cfg.proxy.extra_models])
        try:
            result = run_review(JobPaths(job_dir, src), cfg, token, f"tanuki-eval-{case.name}",
                                logs / "transcript.jsonl")
        finally:
            cost = proxy.unregister(token).cost_usd
        failed.cost_usd = cost
        if result.structured is None:
            failed.error = "timed out" if result.timed_out else "no structured output"
            return failed
        (logs / "findings.json").write_text(json.dumps(result.structured, indent=2))
        s = score(case, parse_findings(result.structured))
        s.cost_usd = cost
        return s
    except (ValueError, FindingsError, subprocess.CalledProcessError) as e:
        failed.error = str(e) or type(e).__name__
        return failed
    finally:
        remove_tree(work)


def run_eval(cfg: Config, cases: list[Case], mirror: Mirror, rules_sha: str, proxy,
             out: Path | None = None) -> list[CaseScore]:
    out = out or cfg.state_dir / "eval" / "latest"
    ensure_commits(mirror, [c.base for c in cases] + [rules_sha])
    with ThreadPoolExecutor(max_workers=cfg.review.concurrency) as pool:
        futures = [pool.submit(_run_case, cfg, c, mirror, rules_sha, proxy, out, -(i + 1))
                   for i, c in enumerate(cases)]
        scores = [f.result() for f in futures]
    (out / "report.md").write_text(report(scores))
    return scores
