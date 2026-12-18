#!/usr/bin/env bash
# Check the VM's network rules from inside the VM. Every line must say PASS.
# Pass the addresses that must stay unreachable: the host's LAN address, the router, ...
set -euo pipefail

[ $# -ge 1 ] || { echo "usage: $0 <lan-ip>..." >&2; exit 2; }

fails=0
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; fails=$((fails + 1)); }
http_code() { curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$1" || true; }
closed() { ! timeout 5 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }

if getent hosts api.github.com >/dev/null; then pass "DNS resolves api.github.com"; else fail "DNS"; fi

code=$(http_code https://api.github.com)
if [ "$code" = 200 ]; then pass "api.github.com: HTTP 200"; else fail "api.github.com: HTTP $code"; fi

code=$(http_code https://api.anthropic.com)
if [ "$code" != 000 ]; then pass "api.anthropic.com: HTTP $code"; else fail "api.anthropic.com unreachable"; fi

gateway=$(ip -4 route show default | awk '{print $3; exit}')
if [ -z "$gateway" ]; then
  fail "no default gateway"
elif closed "$gateway" 22; then
  pass "gateway $gateway: TCP 22 blocked"
else
  fail "gateway $gateway: TCP 22 reachable"
fi

for ip in "$@"; do
  for port in 22 80; do
    if closed "$ip" "$port"; then pass "$ip: TCP $port blocked"; else fail "$ip: TCP $port reachable"; fi
  done
done

[ "$fails" -eq 0 ] || { echo "$fails check(s) failed" >&2; exit 1; }
