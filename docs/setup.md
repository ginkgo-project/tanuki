# Setting up Tanuki

Tanuki runs in a VM on one host. Inside the VM, as the user `tanuki`:

- `tanuki.service` (systemd user unit) polls GitHub, prepares reviews and
  posts them. It holds the GitHub App key.
- `tanuki-proxy` (Podman container, Quadlet unit) is the only way to the model
  API. It holds the API key and is the only member of the internal network
  besides the review containers.
- One review container per job, on the internal network, with no secrets.

## 1. The GitHub App

Create the App under the organization (Settings, Developer settings, GitHub
Apps, New GitHub App):

- name `gko-tanuki`; homepage the Tanuki repository;
- webhook: off (Tanuki polls, nothing listens);
- repository permissions: Contents read, Issues read and write, Pull requests
  read and write, Metadata read; organization permissions: Members read;
  nothing else (no Contents write, no Administration);
- no events; installable only on this account.

On the App's settings page, note the App ID (it goes into `config.toml`) and
generate a private key (`app.pem`). Install the App on the repositories
Tanuki serves only, and list the same repositories in `config.toml`.

## 2. Secrets and configuration

All four files live in `~tanuki/.config/tanuki/` inside the VM, owned by
`tanuki`, mode 0600. They are never committed and never copied anywhere else.

| File | What | Used by |
|---|---|---|
| `app.pem` | the App's private key | `tanuki.service` only |
| `anthropic.key` | the model API key (a key for Tanuki alone, in a workspace with a spending limit if the account offers one) | the proxy only |
| `proxy-admin.token` | a random token for the proxy's admin API: `openssl rand -hex 32` | both |
| `config.toml` | from `config.example.toml`: App ID, repositories, allowlist or teams, model prices, budgets; no secrets | both |

In `config.toml`, set `state_dir = "/home/tanuki/.local/state/tanuki"` and
check the model's prices against the provider's price list; the example
carries the date they were copied. Give every price level the model has: the
5-minute and 1-hour cache writes, and a `long_context` table if longer prompts
cost more. The proxy prices each request at its own level, and refuses models
without a price.

The proxy passes the client's own identification (user agent and the client's
`anthropic-*`, `x-stainless-*` and `x-claude-code-*` headers) through to the
API, so the provider sees the requests as Claude Code's. It never forwards
credentials or a workspace choice.

## 3. The VM

On the host, from a checkout of the Tanuki repository:

```sh
sudo deploy/vm/create-vm.sh            # --dry-run prints the commands
lxc file push -r deploy tanuki/root/
lxc exec tanuki -- bash /root/deploy/vm/provision.sh
lxc exec tanuki -- bash /root/deploy/vm/check-network.sh <host LAN IP> <router IP>
```

`create-vm.sh` needs an initialized LXD (`sudo lxd init --minimal`). It
creates the bridge `tanukibr0` (`--subnet`, default `10.217.42.0/24`), the ACL
`tanuki-egress` and the VM (`--name`, `--cpus`, `--memory`, `--disk`; defaults
tanuki, 4, 12GiB, 50GiB), which starts with the host. The VM reaches the
internet; private, link-local and carrier-grade NAT addresses (the host and
the local network) are rejected, and nothing can connect to the VM. The VM
uses a static address and public DNS servers. Administrators reach it only
with `lxc exec` on the host.

If Docker is installed on the host, its FORWARD policy (DROP) would cut the
bridge off. `create-vm.sh` then also installs `tanuki-docker-forward.service`,
which inserts two `DOCKER-USER` rules for `tanukibr0` (traffic from the bridge,
and replies to it) whenever Docker starts. They only get the VM's traffic past
Docker's chain; the ACL still rejects private addresses.

`check-network.sh` must print only PASS lines. If DNS or the internet fails,
check `lxc network show tanukibr0` and `lxc network acl show tanuki-egress`;
if the ACL cannot be made to work, replace it with nftables rules on
`tanukibr0` that reject the same ranges.

Copy the secrets in (find the uid with `lxc exec tanuki -- id -u tanuki`):

```sh
for f in app.pem anthropic.key proxy-admin.token config.toml; do
  lxc file push --uid <uid> --gid <uid> --mode 0600 "$f" "tanuki/home/tanuki/.config/tanuki/$f"
done
```

Then delete the local copies, or keep them only where the organization keeps
its other credentials.

## 4. Deploying

Releases are tags of the Tanuki repository. In the VM, as `tanuki`
(`lxc exec tanuki -- sudo -iu tanuki`; `provision.sh` makes that login set
`XDG_RUNTIME_DIR`, which `podman` and `systemctl --user` need):

```sh
git clone https://github.com/ginkgo-project/tanuki.git ~/tanuki   # first time only
~/tanuki/deploy/deploy.sh v0.1.0
```

`deploy.sh` checks the secret files and their modes, checks out the tag,
installs the dependencies, checks the configuration, builds the reviewer and
proxy images (versions pinned in `deploy/versions.env`), installs the units
and restarts the proxy and the service. Running reviews are interrupted and
run again after the restart.

Operations:

- logs: `journalctl --user -u tanuki -f` and `journalctl --user -u tanuki-proxy`;
- per job: `<state_dir>/jobs/<id>/` (prompt, transcript, findings, payload,
  usage), kept `log_retention_days`;
- a review by hand, printed and not posted:
  `~/tanuki/.venv/bin/tanuki review-pr --config ~/.config/tanuki/config.toml --repo OWNER/NAME --pr N`;
- the evaluation: `eval/README.md`.

## 5. Rotating secrets

Rotate a secret when someone with access leaves, when it may have leaked, and
at least yearly. Do it when no review is running (`podman ps` shows no
`tanuki-job-*` container): restarting the proxy forgets the running reviews'
tokens.

- **App key:** generate a new private key on the App's settings page, push it
  as `app.pem`, `systemctl --user restart tanuki`, check that a command gets
  its 👀, then delete the old key on the settings page.
- **Model API key:** create a new key, push it as `anthropic.key`,
  `systemctl --user restart tanuki-proxy tanuki`, run a review, then revoke
  the old key.
- **Proxy admin token:** `openssl rand -hex 32 > proxy-admin.token`, push it,
  `systemctl --user restart tanuki-proxy tanuki`.
- **Configuration:** push `config.toml` and restart both; the proxy reads the
  prices at start.

## 6. A second maintainer

At least two maintainers should be able to operate Tanuki:

- the App: an organization owner, or a member made App manager of
  `gko-tanuki` (organization settings, Developer settings);
- the model API account: a member of the workspace that owns the key;
- the VM: through an account on the host that may run `lxc` (the `lxd`
  group). While the host has a single administrator, nobody else can reach
  the VM; before every maintainer relies on Tanuki, a second maintainer gets
  host access or Tanuki moves to a host the team runs. Moving is a reinstall:
  `create-vm.sh`, `provision.sh`, the secrets and `deploy.sh` on the new host.
