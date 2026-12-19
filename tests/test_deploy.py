import configparser
import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


def unit(path: Path) -> configparser.ConfigParser:
    p = configparser.ConfigParser(strict=False, interpolation=None)
    p.optionxform = str
    p.read_string(path.read_text())
    return p


def multi(path: Path, key: str) -> list[str]:
    return [line.split("=", 1)[1] for line in path.read_text().splitlines() if line.startswith(f"{key}=")]


def test_scripts_pass_shellcheck():
    scripts = sorted(DEPLOY.rglob("*.sh"))
    assert {s.name for s in scripts} >= {"create-vm.sh", "provision.sh", "check-network.sh", "deploy.sh"}
    r = subprocess.run(["shellcheck", "--severity=style", *map(str, scripts)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
    for s in scripts:
        lines = s.read_text().splitlines()
        assert lines[0] == "#!/usr/bin/env bash" and "set -euo pipefail" in lines[:8], s


def fake_path(tmp_path):
    """A PATH whose lxc and sudo only log their calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("lxc", "lxd", "snap"):
        f = bin_dir / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> {tmp_path}/calls.log\nexit 0\n')
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return f"{bin_dir}:{os.environ['PATH']}"


def test_create_vm_dry_run(tmp_path):
    r = subprocess.run(["bash", str(DEPLOY / "vm" / "create-vm.sh"), "--dry-run"], capture_output=True,
                       text=True, env={**os.environ, "PATH": fake_path(tmp_path)})
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "lxc launch ubuntu:24.04 tanuki --vm" in out
    for want in ("limits.cpu=4", "limits.memory=12GiB", "size=50GiB", "boot.autostart=true"):
        assert want in out, want
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10",
                "fc00::/7", "fe80::/10"):
        assert net in out, net
    assert "security.acls" in out and "1.1.1.1" in out
    assert not (tmp_path / "calls.log").exists()


def test_create_vm_dry_run_options(tmp_path):
    r = subprocess.run(["bash", str(DEPLOY / "vm" / "create-vm.sh"), "--dry-run", "--name", "tk2", "--cpus", "2",
                        "--memory", "8GiB", "--disk", "30GiB"], capture_output=True, text=True,
                       env={**os.environ, "PATH": fake_path(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert "lxc launch ubuntu:24.04 tk2 --vm" in r.stdout
    assert "limits.cpu=2" in r.stdout and "limits.memory=8GiB" in r.stdout and "size=30GiB" in r.stdout


def test_create_vm_rejects_unknown_option(tmp_path):
    r = subprocess.run(["bash", str(DEPLOY / "vm" / "create-vm.sh"), "--dry-run", "--bogus"],
                       capture_output=True, text=True, env={**os.environ, "PATH": fake_path(tmp_path)})
    assert r.returncode == 2 and "usage" in r.stderr.lower()


def test_check_network_needs_lan_ips():
    r = subprocess.run(["bash", str(DEPLOY / "vm" / "check-network.sh")], capture_output=True, text=True)
    assert r.returncode == 2 and "usage" in r.stderr.lower()


def test_deploy_needs_tag():
    r = subprocess.run(["bash", str(DEPLOY / "deploy.sh")], capture_output=True, text=True)
    assert r.returncode == 2 and "usage" in r.stderr.lower()


def test_proxy_quadlet_never_mounts_app_key():
    path = DEPLOY / "quadlet" / "tanuki-proxy.container"
    text = path.read_text()
    assert "app.pem" not in text and "private_key" not in text
    c = unit(path)["Container"]
    assert c["Image"] == "localhost/tanuki-proxy:latest" and c["ContainerName"] == "tanuki-proxy"
    assert multi(path, "Network") == ["tanuki-internal.network", "podman"]
    assert multi(path, "PublishPort") == ["127.0.0.1:8080:8080"]
    volumes = multi(path, "Volume")
    assert sorted(v.split(":")[0].rsplit("/", 1)[1] for v in volumes) == [
        "anthropic.key", "config.toml", "proxy-admin.token"]
    assert all(v.endswith(":ro") for v in volumes)
    assert c["ReadOnly"] == "true" and c["DropCapability"] == "ALL" and c["NoNewPrivileges"] == "true"


def test_internal_network_quadlet():
    n = unit(DEPLOY / "quadlet" / "tanuki-internal.network")["Network"]
    assert n["NetworkName"] == "tanuki-internal" and n["Internal"] == "true"


def test_service_unit():
    u = unit(DEPLOY / "systemd" / "tanuki.service")
    assert u["Service"]["ExecStart"] == "%h/tanuki/.venv/bin/tanuki serve --config %h/.config/tanuki/config.toml"
    assert u["Service"]["Restart"] == "always"
    assert u["Unit"]["Requires"] == "tanuki-proxy.service" and u["Unit"]["After"] == "tanuki-proxy.service"
    assert u["Install"]["WantedBy"] == "default.target"


def test_proxy_image_command_matches_quadlet_mounts():
    cf = (DEPLOY / "proxy" / "Containerfile").read_text()
    targets = {v.split(":")[1] for v in multi(DEPLOY / "quadlet" / "tanuki-proxy.container", "Volume")}
    for t in targets:
        assert t in cf, t
    assert "app.pem" not in cf


def test_versions_pin_uv_and_claude_code():
    pins = dict(line.split("=", 1) for line in (DEPLOY / "versions.env").read_text().split() if "=" in line)
    assert set(pins) >= {"CLAUDE_CODE_VERSION", "UV_VERSION"}


def test_setup_doc_covers_secrets_and_rotation():
    doc = (ROOT / "docs" / "setup.md").read_text()
    for want in ("app.pem", "anthropic.key", "proxy-admin.token", "config.toml", "0600", "create-vm.sh",
                 "provision.sh", "check-network.sh", "deploy.sh", "Rotat", "second maintainer"):
        assert want in doc, want


def test_create_vm_lets_the_bridge_through_docker(tmp_path):
    path = fake_path(tmp_path)
    docker = tmp_path / "bin" / "docker"
    docker.write_text(f'#!/bin/sh\necho "docker $*" >> {tmp_path}/calls.log\nexit 0\n')
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    r = subprocess.run(["bash", str(DEPLOY / "vm" / "create-vm.sh"), "--dry-run"], capture_output=True,
                       text=True, env={**os.environ, "PATH": path})
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "/etc/systemd/system/tanuki-docker-forward.service" in out
    assert "DOCKER-USER -i tanukibr0 -j ACCEPT" in out
    assert "DOCKER-USER -o tanukibr0 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT" in out
    assert "systemctl enable --now tanuki-docker-forward.service" in out
    assert not (tmp_path / "calls.log").exists()


def test_setup_doc_mentions_docker_forwarding():
    assert "DOCKER-USER" in (ROOT / "docs" / "setup.md").read_text()


def test_runtime_dir_set_before_any_podman_or_systemctl_call():
    # sudo -iu tanuki leaves XDG_RUNTIME_DIR unset; podman would then pick another run root
    # than the systemd units and refuse to start their containers.
    text = (DEPLOY / "deploy.sh").read_text()
    export = text.index("export XDG_RUNTIME_DIR")
    assert export < text.index("podman build") and export < text.index("systemctl --user")
    assert export < text.index("TANUKI_DEPLOY_STAGE=2 exec")
    prov = (DEPLOY / "vm" / "provision.sh").read_text()
    assert ".profile" in prov and "export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/" in prov
