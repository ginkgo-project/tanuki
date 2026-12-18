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
