#!/usr/bin/env bash
# Deploy a tagged release. Run inside the VM as the tanuki user: deploy.sh <tag>
# Checks out the tag in ~/tanuki, then continues with that tag's copy of this script.
set -euo pipefail

[ $# -eq 1 ] || { echo "usage: $0 <tag>" >&2; exit 2; }
tag=$1
dir=$HOME/tanuki
conf=$HOME/.config/tanuki
repo=${TANUKI_REPO_URL:-https://github.com/ginkgo-project/tanuki.git}

[ "$(id -un)" = tanuki ] || { echo "run as the tanuki user" >&2; exit 1; }
# sudo -iu leaves this unset; podman and the systemd units must agree on it.
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
for f in config.toml app.pem anthropic.key proxy-admin.token; do
  [ -f "$conf/$f" ] || { echo "missing $conf/$f (see docs/setup.md)" >&2; exit 1; }
  mode=$(stat -c %a "$conf/$f")
  [ "$mode" = 600 ] || { echo "$conf/$f has mode $mode, expected 0600" >&2; exit 1; }
done

if [ "${TANUKI_DEPLOY_STAGE:-1}" = 1 ]; then
  [ -d "$dir/.git" ] || git clone -q "$repo" "$dir"
  git -C "$dir" fetch -q --tags --force origin
  git -C "$dir" -c advice.detachedHead=false checkout -q "refs/tags/$tag"
  TANUKI_DEPLOY_STAGE=2 exec bash "$dir/deploy/deploy.sh" "$tag"
fi

cd "$dir"
uv sync --frozen --no-dev
.venv/bin/python -c 'import sys; from tanuki.config import load_config; load_config(sys.argv[1])' \
  "$conf/config.toml"
podman build -q --build-arg-file deploy/versions.env -t localhost/tanuki-reviewer:latest deploy/reviewer
podman build -q --build-arg-file deploy/versions.env -t localhost/tanuki-proxy:latest \
  -f deploy/proxy/Containerfile .

install -d "$HOME/.config/containers/systemd" "$HOME/.config/systemd/user"
install -m 0644 deploy/quadlet/tanuki-internal.network deploy/quadlet/tanuki-proxy.container \
  "$HOME/.config/containers/systemd/"
install -m 0644 deploy/systemd/tanuki.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable tanuki.service
systemctl --user restart tanuki-proxy.service tanuki.service
sleep 3
systemctl --user is-active tanuki-proxy.service tanuki.service
echo "Deployed $tag."
