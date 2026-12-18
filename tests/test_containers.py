"""Tests that need podman and the built reviewer image; opt in with TANUKI_CONTAINER_TESTS=1."""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("TANUKI_CONTAINER_TESTS") != "1",
                                reason="set TANUKI_CONTAINER_TESTS=1 to run container tests")

VERSIONS = Path(__file__).resolve().parents[1] / "deploy" / "versions.env"


def test_reviewer_image_runs_claude():
    pinned = dict(line.split("=", 1) for line in VERSIONS.read_text().split() if "=" in line)
    out = subprocess.run(["podman", "run", "--rm", "--network", "none", "localhost/tanuki-reviewer:latest",
                          "claude", "--version"], check=True, capture_output=True, text=True).stdout
    assert out.startswith(pinned["CLAUDE_CODE_VERSION"])


def test_reviewer_image_has_ripgrep_and_runs_as_node():
    out = subprocess.run(["podman", "run", "--rm", "--network", "none", "localhost/tanuki-reviewer:latest",
                          "sh", "-c", "rg --version | head -1; id -un"], check=True, capture_output=True,
                         text=True).stdout.split("\n")
    assert out[0].startswith("ripgrep") and out[1] == "node"


EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
REVIEWER = "localhost/tanuki-reviewer:latest"
PROXY = "localhost/tanuki-proxy:latest"
# Prints the HTTP statuses of the given requests, comma-separated; "error" if a request fails.
NODE = """
const [base, ...specs] = process.argv.slice(1);
(async () => {
  const out = [];
  for (const s of specs) {
    const [method, path, key, model] = s.split(' ');
    try {
      const r = await fetch(base + path, {method, signal: AbortSignal.timeout(10000),
        headers: {'x-api-key': key, 'content-type': 'application/json', 'anthropic-version': '2023-06-01'},
        body: method === 'POST' ? JSON.stringify({model, max_tokens: 1, messages: []}) : undefined});
      out.push(r.status);
    } catch (e) { out.push('error'); }
  }
  console.log(out.join(','));
})();
"""


def podman(*args, check=True):
    return subprocess.run(["podman", *args], check=check, capture_output=True, text=True)


@pytest.fixture
def internal_net():
    name = f"tanuki-test-net-{os.getpid()}"
    podman("network", "create", "--internal", name)
    yield name
    podman("network", "rm", "-f", name, check=False)


@pytest.fixture
def proxy(tmp_path, internal_net):
    import socket
    import time
    import httpx
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "config.toml").write_text(EXAMPLE.read_text())
    (secrets / "anthropic.key").write_text("not-a-real-key\n")
    admin = "a" * 40
    (secrets / "proxy-admin.token").write_text(admin + "\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    name = f"tanuki-test-proxy-{os.getpid()}"
    mounts = []
    for f, target in (("config.toml", "/run/tanuki/config.toml"), ("anthropic.key", "/run/secrets/anthropic.key"),
                      ("proxy-admin.token", "/run/secrets/proxy-admin.token")):
        mounts += ["-v", f"{secrets / f}:{target}:ro"]
    podman("run", "-d", "--name", name, "--network", internal_net, "--network", "podman",
           "-p", f"127.0.0.1:{port}:8080", "--read-only", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", *mounts, PROXY)
    admin_url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                httpx.get(admin_url + "/admin/jobs/x", timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            pytest.fail("proxy did not start: " + podman("logs", name, check=False).stderr)
        yield {"net": internal_net, "name": name, "admin_url": admin_url, "admin": admin}
    finally:
        podman("rm", "-f", name, check=False)


def reviewer_node(net, *args):
    r = podman("run", "--rm", "--network", net, "--read-only", "--cap-drop", "ALL", "--user", "1000:1000",
               REVIEWER, "node", "-e", NODE, *args, check=False)
    return r.stdout.strip(), r


def test_review_container_has_no_internet(internal_net):
    out, r = reviewer_node(internal_net, "https://api.github.com", "GET / x x")
    assert out == "error", r.stderr


def test_review_container_reaches_proxy_only_with_valid_token(proxy):
    import httpx
    token = "t" * 40
    r = httpx.post(proxy["admin_url"] + "/admin/jobs", headers={"authorization": f"Bearer {proxy['admin']}"},
                   json={"token": token, "job_id": 1, "budget_usd": 1.0, "models": ["claude-haiku-5-5"]})
    assert r.status_code == 201, r.text
    out, res = reviewer_node(proxy["net"], f"http://{proxy['name']}:8080",
                             "POST /v1/messages bad claude-haiku-5-5",
                             f"POST /v1/messages {token} claude-opus-5-5",
                             f"GET /admin/jobs/{token} {token} x")
    # Bad token: 401. Good token, model not allowed: 403, without reaching the upstream. No admin access.
    assert out == "401,403,401", res.stderr
