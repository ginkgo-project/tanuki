#!/usr/bin/env bash
# Prepare a fresh VM for Tanuki. Run once inside the VM as root, from the pushed
# deploy directory (lxc exec tanuki -- bash /root/deploy/vm/provision.sh).
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
uv_version=$(sed -n 's/^UV_VERSION=//p' "$here/../versions.env")
[ -n "$uv_version" ] || { echo "no UV_VERSION in $here/../versions.env" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q podman uidmap passt netavark aardvark-dns git curl ca-certificates

if [ "$(uv --version 2>/dev/null | cut -d' ' -f2)" != "$uv_version" ]; then
  curl -LsSf "https://astral.sh/uv/$uv_version/install.sh" |
    env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

id tanuki >/dev/null 2>&1 || useradd --create-home --shell /bin/bash tanuki
if ! grep -q '^tanuki:' /etc/subuid; then
  usermod --add-subuids 200000-265535 --add-subgids 200000-265535 tanuki
fi
loginctl enable-linger tanuki
install -d -m 0700 -o tanuki -g tanuki /home/tanuki/.config /home/tanuki/.config/tanuki
# Login shells (sudo -iu tanuki) get the runtime directory podman and systemctl --user need.
if ! grep -q XDG_RUNTIME_DIR /home/tanuki/.profile 2>/dev/null; then
  # shellcheck disable=SC2016  # expanded in tanuki's shell, not here
  printf '%s\n' 'export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}' >> /home/tanuki/.profile
  chown tanuki:tanuki /home/tanuki/.profile
fi
echo "Provisioned. Put the secrets in /home/tanuki/.config/tanuki (mode 0600), then deploy as tanuki."
