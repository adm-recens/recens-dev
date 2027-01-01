# recens-dev

`recens-dev` is a local, single-host development harness for multiple web
applications. It turns a project source tree into an immutable runtime image,
runs it as a disposable testbox, and exposes it to devices on the LAN while
keeping the testbox isolated from the internet, other LAN hosts, the devbox,
and other applications.

It is a development tool, not a production platform. The production App Store
is a separate product built with this harness; its catalogue, authentication,
routing, and data do not belong here.

## What it provides

- **Devbox** — one rootless container per installation with opencode (starting
  in Plan mode), pinned skills/plugins, MCP servers, Chromium, `podman-remote`,
  and the `recens` CLI. The root filesystem is read-only; only the projects
  root, minimal opencode state, harness state, and the Podman socket are
  mounted. Writes require host approval in the opencode TUI. Media/Android tools
  are intentionally not baked in; `toolboxes/` holds placeholders for future
  on-demand containers.
- **Host paste** — a session-scoped clipboard bridge lets text, images, PDFs,
  and file-manager copies from the host be pasted into opencode chat; imported
  files land in a read-only per-session inbox.
- **Per-app testboxes** — immutable runtime images, one active testbox per
  application, reachable on loopback and an explicit LAN address.
- **Shared PostgreSQL** — one container, no host-published port, per-app
  development and test databases with least-privilege roles.
- **Incoming-only networking** — direct publication when the host proves it
  safe, otherwise a pinned per-app nginx ingress.
- **Iterations** — build cache, immutable image records, retained history,
  rollback, and scoped image pruning.
- **Database safety** — snapshots before migration, restore on failed deploys,
  explicit reset/snapshot/restore.
- **Owned state** — a manifest, ownership labels, and exact-ID cleanup. No
  Compose, no image registry, no daemon, no host-wide pruning.
- **Clear operations** — a plain 3-line `Done / Now / Next` progress display,
  a complete redacted JSONL event log (`recens history`), and idempotent
  reboot resume through `recens up`.
- **Safer AI credentials** — only `OPENROUTER_API_KEY`, `MOONSHOT_API_KEY`,
  and `GEMINI_API_KEY` from the host environment, forwarded only into a
  `recens work` or `recens open` session; never persisted, logged, or copied
  into builds.

## Requirements

- Linux with **rootless Podman** (the socket must be usable by the invoking
  user).
- **Python 3.9+**.
- A non-loopback IPv4 LAN address.
- Outbound network access for the first image build/pull (pinned base images,
  npm packages, and the static `podman-remote` client). Runtime operations do
  not fetch upstream code.
- A phone, tablet, or second LAN machine to verify the LAN endpoint.
- Optional host clipboard tools (`wl-paste` on Wayland, or `xclip`/`xsel` on
  X11) for clipboard image/file paste; terminal text paste works without them.

The harness does not install Podman or host packages. `recens doctor` reports
missing prerequisites and the firewall rule to apply. Compose is not used.
macOS and Windows are not claimed supported; Linux is the verified target.

## Quick start

```bash
git clone https://github.com/adm-recens/recens-dev.git
cd recens-dev

# Find your host's non-loopback LAN IPv4:
#   ip -4 -o addr show scope global
LAN_IP=192.168.1.50   # replace with your host's LAN IPv4
./recens up --lan-address "$LAN_IP"
./recens doctor

# `up` installs ~/.local/bin/recens so bare `recens` works from any folder
# under ~/Projects (ensure ~/.local/bin is on PATH).

# Create the projects root (and copy the sample app).
mkdir -p ~/Projects
cp -r examples/sampleapp ~/Projects/sampleapp
./recens app add sampleapp
./recens build sampleapp
./recens test sampleapp
./recens status

# Export one key in this host shell; it is reused for every project.
read -rsp "OpenRouter API key: " OPENROUTER_API_KEY && echo && export OPENROUTER_API_KEY
./recens work sampleapp

# Open opencode from any folder under ~/Projects (bare `recens open` uses cwd):
cd ~/Projects/sampleapp && recens open
# or explicitly from the checkout:
./recens open sampleapp
```

Provider keys are read only from the host environment at `recens work`/`recens open`
time; set one once per host shell session and use it for any project. The harness
never writes keys to config, state, logs, images, or project files. OpenRouter
models (such as `openrouter/deepseek/deepseek-v4.1-flash-1214`) only appear when
`OPENROUTER_API_KEY` is present in the opencode session; use `/models` or pass
`--model provider/model` to `work`/`open`. See the
[user guide](docs/user-guide.md) for detailed key, LAN-address, and working-directory
instructions. After a host reboot, run `./recens up` again to resume the stored
installation.


`recens app add` requires the project to be under the configured projects root
and to contain a `recens.json` descriptor. See
[docs/user-guide.md](docs/user-guide.md) for the descriptor, walkthrough, and
troubleshooting.

The repository includes an example fixture at
[examples/sampleapp/](examples/sampleapp/). It is used by the integration test
and can be copied into the projects root to try the loop.

## Commands

| Command | Purpose |
|---|---|
| `recens up [--reprobe]` | Ensure core networks, PostgreSQL, devbox, network capability, and registered apps are running. Idempotent. |
| `recens status` | Show installation, capability, core containers, and app URLs/state. |
| `recens doctor` | Read-only prerequisite, state, mount, image, database, firewall, provider-key presence, and project leak checks. |
| `recens history [--limit N] [--app SLUG] [--json]` | Show recent harness event log entries (redacted). |
| `recens app add PATH` | Register a project under the projects root. |
| `recens app remove SLUG [--purge]` | Remove an app's containers/network/images/config; preserve DB/data/snapshots/secrets unless `--purge`. |
| `recens app list` | List registered applications. |
| `recens build SLUG` | Build the `runtime` target as a new immutable iteration. |
| `recens deploy SLUG [--iteration ID] [--fresh-db] [--no-smoke]` | Replace the active testbox, applying the DB policy and health/smoke checks. |
| `recens test SLUG [--iteration ID] [--no-smoke]` | Deploy with a fresh test database, migrations, seed, and smoke checks. |
| `recens rollback SLUG [--iteration ID]` | Restore a retained iteration, with snapshot handling when the schema changed. |
| `recens db reset SLUG --yes` | Stop the testbox, reset the test DB from migrations and seed, restart it. |
| `recens db snapshot SLUG [FILE]` | Write a compressed test-database snapshot. |
| `recens db restore SLUG FILE --yes` | Restore the test database from a snapshot and restart the current testbox. |
| `recens logs SLUG [--ingress] [--no-follow]` | Show/follow the testbox or ingress logs. |
| `recens prune [--yes]` | Preview/remove old harness-owned iteration images. |
| `recens remove [--purge]` | Stop/remove harness containers and networks; `--purge` deletes owned data/images/state/logs. |
| `recens work SLUG [--model PROVIDER/MODEL]` | Open opencode in the devbox on the app with its development database URL. |
| `recens open [PATH] [--model PROVIDER/MODEL]` | Open opencode in the devbox without an application. With no `PATH`, uses the current directory if it is under the projects root; otherwise errors. Explicit relative paths are resolved from the projects root. |
| `recens version` | Print the harness version. |

Run `recens <command> --help` for accepted flags. Common flags:
`--config`, `--state`, `--projects-root`, `--lan-address`, and `--yes`.

## Documentation

- [User guide](docs/user-guide.md) — installation, first app, daily loop, DBs,
  devbox, LAN/ingress, rollback, removal, troubleshooting.
- [Reference](docs/reference.md) — CLI details, descriptor fields, state layout,
  labels, image pins, environment variables.
- [Security](docs/security.md) — trust boundaries, isolation, secrets, network,
  firewall, and destructive-operation rules.
- [PLAN.md](PLAN.md) — product goals, architecture, milestones, and design
  boundaries.
- [AGENTS.md](AGENTS.md) — session context and rules for coding agents working
  in this repository.

## Safety model

- Testboxes are incoming-only: they can receive LAN/loopback traffic and reach
  their test database, but cannot initiate connections to the internet, other
  LAN hosts, the devbox, or another application network.
- Host ports bind only to loopback and the explicitly configured LAN IPv4
  address; `0.0.0.0` is never used.
- PostgreSQL is never LAN-published and has no host port.
- The source tree is never mounted into a testbox; the harness never edits or
  deletes project directories.
- Testboxes run non-root with a read-only rootfs, dropped capabilities, no host
  socket, and no source mount.
- The devbox runs with a read-only rootfs, a minimal set of writable opencode
  state volumes, the configured projects root (also at its host path), the
  harness state/config, a read-only `/attachments` inbox, and the rootless
  Podman socket; a wrapper refuses to launch opencode outside the projects
  root. Opencode edit/write attempts ask the host user per path for the
  session; shell commands use a read-only allowlist and ask otherwise. This is
  tool-level approval plus filesystem confinement, not a hostile-agent jail:
  the Podman socket still grants the host user's rootless-container authority.
- Resources are resolved from the manifest and ownership labels using exact
  recorded IDs. Name-pattern cleanup and host-wide pruning are not used.
- Secrets live outside Git under the state directory with restricted
  permissions. Harness event logs contain no secrets and redact known values;
  provider keys are host-environment only and are stripped from build, deploy,
  test, and testbox environments. Builds refuse to run if a present key value
  is found in the build context.

The devbox holds the host user's rootless Podman socket so opencode can build
and deploy iterations. That grants the host user's rootless-container
authority; see [docs/security.md](docs/security.md).

## Verification

```bash
python3 tests/unit.py
./recens doctor

# Real rootless Podman, temporary installation, cleans up after itself.
python3 tests/integration.py --lan-address <host-lan-ip>
```

The integration test uses a temporary state/projects root, starts a real devbox
and PostgreSQL, verifies the read-only devbox mounts, launcher creation, and
opencode permission/read-only MCP configuration, deploys two applications,
checks ingress and no-egress, tests database isolation, forces a failing
deployment and checks rollback/snapshot restore, exercises pruning, verifies
scoped removal, and checks that sentinel provider keys never reach logs, state,
containers, images, or builds. It does not replace a real phone/laptop check on
the LAN or an interactive TUI paste check.

## Repository layout

```text
recens                  executable CLI entry point
recens_dev/             Python 3 standard-library implementation
devbox/                 devbox Containerfile, opencode config, vendored assets
examples/sampleapp/     runtime fixture with migrations, seed, smoke
tests/                  unit checks and real-Podman integration test
docs/                   user guide, reference, security
AGENTS.md, PLAN.md      product/session design context
```

No license file has been selected yet.
