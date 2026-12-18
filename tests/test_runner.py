import dataclasses
import json
import os
import stat
from pathlib import Path

import pytest

from tanuki.config import ContainerConfig, load_config
from tanuki.runner import AgentResult, build_podman_args, parse_stream, run_review
from tanuki.workspace import JobPaths

FIX = Path(__file__).parent / "fixtures"
EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
TOKEN = "t" * 40


def test_args_exact():
    paths = JobPaths(Path("/var/logs/7/job"), Path("/var/work/7/src"))
    args = build_podman_args(paths, ContainerConfig(), "claude-haiku-5-5", 1.5, TOKEN, '{"type":"object"}', "tanuki-job-7")
    assert args == [
        "podman", "run", "--rm", "-i", "--name", "tanuki-job-7", "--network", "tanuki-internal",
        "--read-only", "--tmpfs", "/tmp:rw,size=256m", "--tmpfs", "/home/node:rw,size=256m,mode=0700,U",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--cpus", "1.0", "--memory", "1536m",
        "--pids-limit", "256", "--user", "1000:1000",
        "-v", "/var/logs/7/job:/job:ro", "-v", "/var/work/7/src:/src:ro", "-w", "/job",
        "-e", "HOME=/home/node", "-e", "ANTHROPIC_BASE_URL=http://tanuki-proxy:8080",
        "-e", f"ANTHROPIC_API_KEY={TOKEN}", "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
        "-e", "DISABLE_AUTOUPDATER=1", "-e", "DISABLE_TELEMETRY=1", "-e", "DISABLE_ERROR_REPORTING=1",
        "localhost/tanuki-reviewer:latest",
        "claude", "-p", "--model", "claude-haiku-5-5", "--safe-mode", "--restricted", "--strict-mcp-config",
        "--no-session-persistence", "--disable-slash-commands", "--add-dir", "/src",
        "--tools", "Read,Glob,Grep", "--allowed-tools", "Read,Glob,Grep",
        "--disallowed-tools", "Skill,Agent,Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch",
        "--json-schema", '{"type":"object"}', "--max-budget-usd", "1.5",
        "--output-format", "stream-json", "--verbose",
    ]


def test_no_secret_in_args(tmp_path):
    cfg = load_config(EXAMPLE)
    api_key, admin = "sk-ant-real-key", "admin-secret-value"
    paths = JobPaths(tmp_path / "job", tmp_path / "src")
    joined = " ".join(build_podman_args(paths, cfg.container, cfg.review.model, 1.0, TOKEN, "{}", "n"))
    assert TOKEN in joined and api_key not in joined and admin not in joined
    assert "app.pem" not in joined and str(cfg.proxy.admin_token_path) not in joined


def test_parse_stream_fixture():
    structured, is_error, cost = parse_stream((FIX / "stream_sample.jsonl").read_text().splitlines())
    assert structured == {"ok": True} and is_error is False and isinstance(cost, float)
    event = json.loads((FIX / "result_event.json").read_text())
    assert event["type"] == "result" and event["structured_output"] == {"ok": True}


def test_parse_stream_without_result():
    lines = (FIX / "stream_sample.jsonl").read_text().splitlines()[:-1]
    assert parse_stream(lines) == (None, True, None)


def test_parse_stream_ignores_garbage_lines():
    lines = ["not json", "", *(FIX / "stream_sample.jsonl").read_text().splitlines()]
    assert parse_stream(lines)[0] == {"ok": True}


def fake_runtime(tmp_path, run_body):
    script = tmp_path / "fake-podman"
    script.write_text(f"""#!/bin/sh
if [ "$1" = kill ]; then echo "$2" >> {tmp_path}/killed.log; exit 0; fi
if [ "$1" = rm ]; then echo "$*" >> {tmp_path}/removed.log; exit 0; fi
{run_body}
""")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def runner_cfg(tmp_path, runtime, timeout_s):
    cfg = load_config(EXAMPLE)
    return dataclasses.replace(cfg, container=dataclasses.replace(cfg.container, runtime=runtime),
                               review=dataclasses.replace(cfg.review, timeout_s=timeout_s))


def job_paths(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "prompt.txt").write_text("review please")
    (job / "findings.schema.json").write_text('{"type":"object"}')
    return JobPaths(job, tmp_path / "src")


def test_run_review_success(tmp_path):
    sample = FIX / "stream_sample.jsonl"
    runtime = fake_runtime(tmp_path, f'cat > {tmp_path}/stdin.txt; cat {sample}; echo done >&2')
    res = run_review(job_paths(tmp_path), runner_cfg(tmp_path, runtime, 30), TOKEN, "tanuki-job-1",
                     tmp_path / "transcript.jsonl")
    assert res.structured == {"ok": True} and not res.is_error and not res.timed_out and res.exit_code == 0
    assert (tmp_path / "stdin.txt").read_text() == "review please"
    assert (tmp_path / "transcript.jsonl").read_text() == sample.read_text()
    assert "done" in res.stderr_tail


def test_run_review_timeout_kills(tmp_path, monkeypatch):
    import tanuki.runner
    monkeypatch.setattr(tanuki.runner, "_KILL_GRACE_S", 1)
    runtime = fake_runtime(tmp_path, "exec sleep 30")
    res = run_review(job_paths(tmp_path), runner_cfg(tmp_path, runtime, 1), TOKEN, "tanuki-job-2",
                     tmp_path / "transcript.jsonl")
    assert res.timed_out and res.structured is None
    assert (tmp_path / "killed.log").read_text().strip() == "tanuki-job-2"


def test_run_review_failure_exit(tmp_path):
    runtime = fake_runtime(tmp_path, "echo boom >&2; exit 3")
    res = run_review(job_paths(tmp_path), runner_cfg(tmp_path, runtime, 30), TOKEN, "n", tmp_path / "t.jsonl")
    assert res.exit_code == 3 and res.is_error and "boom" in res.stderr_tail


def test_run_review_removes_leftover_container_first(tmp_path):
    runtime = fake_runtime(tmp_path, f'test -f {tmp_path}/removed.log || exit 9; cat > /dev/null')
    res = run_review(job_paths(tmp_path), runner_cfg(tmp_path, runtime, 30), TOKEN, "tanuki-job-3",
                     tmp_path / "t.jsonl")
    assert res.exit_code == 0
    assert (tmp_path / "removed.log").read_text().split() == ["rm", "--force", "--ignore", "tanuki-job-3"]
