"""Run one review: headless Claude Code in a locked-down container."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from tanuki.config import Config, ContainerConfig
from tanuki.workspace import JobPaths

_STDERR_TAIL = 4000
_KILL_GRACE_S = 30
_READ_ONLY_TOOLS = "Read,Glob,Grep"
_DENIED_TOOLS = "Skill,Agent,Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch"


@dataclass(frozen=True)
class AgentResult:
    structured: dict | None
    is_error: bool
    cost_usd: float | None
    timed_out: bool
    exit_code: int
    stderr_tail: str


def build_podman_args(paths: JobPaths, c: ContainerConfig, model: str, budget_usd: float,
                      job_token: str, schema_json: str, name: str) -> list[str]:
    return [
        c.runtime, "run", "--rm", "-i", "--name", name, "--network", c.network,
        "--read-only", "--tmpfs", "/tmp:rw,size=256m",
        "--tmpfs", "/home/node:rw,size=256m,mode=0700,U",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--cpus", str(c.cpus), "--memory", c.memory, "--pids-limit", str(c.pids_limit),
        "--user", "1000:1000",
        "-v", f"{paths.job_dir}:/job:ro", "-v", f"{paths.src_dir}:/src:ro", "-w", "/job",
        "-e", "HOME=/home/node", "-e", f"ANTHROPIC_BASE_URL={c.proxy_url}",
        "-e", f"ANTHROPIC_API_KEY={job_token}", "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
        "-e", "DISABLE_AUTOUPDATER=1", "-e", "DISABLE_TELEMETRY=1", "-e", "DISABLE_ERROR_REPORTING=1",
        c.image,
        "claude", "-p", "--model", model, "--safe-mode", "--restricted", "--strict-mcp-config",
        "--no-session-persistence", "--disable-slash-commands", "--add-dir", "/src",
        "--tools", _READ_ONLY_TOOLS, "--allowed-tools", _READ_ONLY_TOOLS,
        "--disallowed-tools", _DENIED_TOOLS,
        "--json-schema", schema_json, "--max-budget-usd", str(budget_usd),
        "--output-format", "stream-json", "--verbose",
    ]


def parse_stream(lines: Iterable[str]) -> tuple[dict | None, bool, float | None]:
    """(structured_output, is_error, total_cost_usd) of the last `result` event."""
    result = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            result = event
    if result is None:
        return None, True, None
    structured = result.get("structured_output")
    cost = result.get("total_cost_usd")
    return (structured if isinstance(structured, dict) else None,
            bool(result.get("is_error")),
            float(cost) if isinstance(cost, (int, float)) else None)


def run_review(paths: JobPaths, cfg: Config, job_token: str, name: str,
               transcript: Path) -> AgentResult:
    schema_json = (paths.job_dir / "findings.schema.json").read_text()
    schema_json = json.dumps(json.loads(schema_json), separators=(",", ":"))
    args = build_podman_args(paths, cfg.container, cfg.review.model, cfg.review.budget_per_review_usd,
                             job_token, schema_json, name)
    prompt = (paths.job_dir / "prompt.txt").read_bytes()
    stderr_path = transcript.with_name(transcript.name + ".stderr")
    timed_out = False
    # A container left over from before a restart would block the name.
    subprocess.run([cfg.container.runtime, "rm", "--force", "--ignore", name], capture_output=True,
                   timeout=60)
    with open(transcript, "wb") as out, open(stderr_path, "wb") as err:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=out, stderr=err)
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            proc.wait(timeout=cfg.review.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            subprocess.run([cfg.container.runtime, "kill", name], capture_output=True, timeout=60)
            try:
                proc.wait(timeout=_KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    stderr_tail = stderr_path.read_bytes()[-_STDERR_TAIL:].decode("utf-8", "replace")
    with open(transcript, encoding="utf-8", errors="replace") as f:
        structured, is_error, cost = parse_stream(f)
    if timed_out:
        structured = None
    return AgentResult(structured, is_error or proc.returncode != 0 or timed_out, cost, timed_out,
                       proc.returncode, stderr_tail)
