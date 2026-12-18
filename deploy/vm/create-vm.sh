#!/usr/bin/env bash
# Create the Tanuki VM. Run on the host with sudo; needs an initialized LXD.
# The VM gets its own bridge and an ACL: it reaches the internet but no private,
# link-local or carrier-grade NAT address (the host included), and nothing gets in.
set -euo pipefail

usage() {
  echo "usage: $0 [--dry-run] [--name tanuki] [--cpus 4] [--memory 12GiB] [--disk 50GiB] [--subnet 10.217.42]" >&2
  exit 2
}

dry=0 name=tanuki cpus=4 memory=12GiB disk=50GiB subnet=10.217.42
while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) dry=1; shift ;;
    --name | --cpus | --memory | --disk | --subnet)
      [ $# -ge 2 ] || usage
      declare "${1#--}=$2"; shift 2 ;;
    *) usage ;;
  esac
done
[[ $name =~ ^[a-z][a-z0-9-]{0,10}$ ]] || usage
[[ $cpus =~ ^[0-9]+$ ]] || usage
[[ $subnet =~ ^10\.[0-9]{1,3}\.[0-9]{1,3}$ ]] || usage
bridge=${name}br0
acl=${name}-egress

run() {
  if [ "$dry" = 1 ]; then printf '%s\n' "$*"; else "$@"; fi
}

if [ "$dry" = 0 ]; then
  command -v lxc >/dev/null || { echo "lxc not found: install LXD (snap install lxd)" >&2; exit 1; }
  if [ -z "$(lxc storage list --format csv 2>/dev/null)" ]; then
    echo "LXD is not initialized; run: sudo lxd init --minimal" >&2
    exit 1
  fi
fi

# Static address and public resolvers, so the VM needs no DHCP or DNS from the bridge.
network_config="version: 2
ethernets:
  lan:
    match:
      name: \"en*\"
    dhcp4: false
    addresses: [$subnet.10/24]
    routes:
      - to: default
        via: $subnet.1
    nameservers:
      addresses: [1.1.1.1, 9.9.9.9]"

run lxc network create "$bridge" ipv4.address="$subnet.1/24" ipv4.nat=true ipv6.address=none
run lxc network acl create "$acl"
run lxc network acl rule add "$acl" egress action=reject \
  destination=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,169.254.0.0/16,100.64.0.0/10
run lxc network acl rule add "$acl" egress action=reject destination=fc00::/7,fe80::/10
run lxc network set "$bridge" security.acls="$acl" \
  security.acls.default.egress.action=allow security.acls.default.ingress.action=reject
run lxc launch ubuntu:24.04 "$name" --vm --network "$bridge" \
  --config limits.cpu="$cpus" --config limits.memory="$memory" --config boot.autostart=true \
  --config cloud-init.network-config="$network_config" --device root,size="$disk"
run lxc exec "$name" -- cloud-init status --wait

cat <<NEXT
Next, from the Tanuki checkout on this host (see docs/setup.md):
  lxc file push -r deploy $name/root/
  lxc exec $name -- bash /root/deploy/vm/provision.sh
  lxc exec $name -- bash /root/deploy/vm/check-network.sh <host LAN IP> <router IP>
NEXT
