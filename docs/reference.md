# recens-dev reference

This is the exact reference for the implemented CLI, descriptor, state files,
labels, and pinned images. For the walkthrough see [user-guide.md](user-guide.md).

## Command line

```text
recens [common options] <command> [command options]
```

Common options are accepted on commands and before the command:

| Option | Meaning |
|---|---|
| `--config PATH` | Config file (default `$XDG_CONFIG_HOME/recens-dev/config.json`). |
| `--state PATH` | State directory (default `$XDG_STATE_HOME/recens-dev`). |
| `--projects-root PATH` | Host path of the projects root. |
| `--lan-address IPv4` | Explicit host LAN address. |
| `--yes` | Confirm destructive operations where required. |
| `--version` | Print the version (root command). |
| `-h`, `--help` | Help for the root command or a subcommand. |

Exit status is `0` on success, non-zero on failure, and `130` on interrupt.
Errors are written to stderr.

### `up`

```text
recens up [--reprobe] [common options]
```

Ensures the core installation is ready:

- creates/loads config and state, generates missing secrets once;
- validates rootless Podman, LAN address, and pinned images;
- pulls `python`, `postgres`, and `nginx` images if missing;
- builds/loads the pinned devbox image (host only);
- creates the devbox and edge networks, PostgreSQL volume/container, and devbox;
- on the host, installs `~/.local/bin/recens` as a symlink to the checkout
  (idempotent; never overwrites a foreign file/symlink; warns if the launcher
  directory is not on `PATH`);
- probes the network and records `direct` or `ingress`;
- ensures registered apps with a current iteration have their testbox/ingress;
- re-probes when `--reprobe` is set, or when the Podman server version or LAN
  address differs from the recorded capability;
- recreates running apps when the capability/mode/LAN changes;
- inside the devbox, skips creating the devbox itself.

While running, stderr shows a plain numbered 3-line block (`Done`, `Now`, `Next`),
updated in place on a TTY; on non-TTY output each step transition is printed and
the final 3-line block is kept. Failures leave the failed step plus a recovery
command, then redacted error detail. Full details (steps, decisions, Podman
commands without secret values, timings, bounded failure output) go to the event
log. `up` is the supported way to resume an existing installation after a host
reboot: containers stay stopped after reboot, while state/config/images/volumes
persist. When no applications are registered, the final `Next` line points to
`./recens app add <path>` and the user guide URL is printed beneath the block.

Requires a non-loopback IPv4 LAN address. If auto-detection is ambiguous, pass
`--lan-address`; the value is saved to config.

### `status`

```text
recens status [common options]
```

Prints installation ID, recorded ingress mode, configured LAN address, devbox
and PostgreSQL running state, and each app's current iteration, container
state (`running`, `stopped`, `not-deployed`, or `pending-recovery`), URL, and
LAN flag. Inside the devbox, deployed apps also include
`devbox_url=http://host.containers.internal:<port>` for Chromium/MCP access from
the container. It does not make HTTP health requests and does not modify state.

### `doctor`

```text
recens doctor [common options]
```

Read-only checks: config, LAN address, present provider-key names (values are
never shown), Podman binary/rootless/server version, secrets/state/event-log
permissions, capability, required images, devbox image/container mounts and
provider-key absence, PostgreSQL container, core networks, per-app project path,
descriptor validity, project secret-pattern scan, current image, testbox
containers/mounts, pending recovery, and a firewall rule hint. Being read-only
means it makes no config/resource changes; when state exists it appends its own
invocation to the event log. Exit status is non-zero if any check fails.

### `history`

```text
recens history [--limit N] [--app SLUG] [--json]
```

Shows recent harness event-log records (default 50, oldest-to-newest among the
selected tail), filtered to events carrying the application slug when `--app`
is given. `--json` emits raw JSONL records. Reads the current log and rotated
backups. This is distinct from `recens logs SLUG` (container logs).

### `app`

```text
recens app add PATH
recens app remove SLUG [--purge]
recens app list
```

- `add`: reads `PATH/recens.json`, validates it, allocates/validates the host
  port, records the app, and generates app secrets. The path must be inside the
  projects root. Requires `up` to have run so the probe image is present for
  host port checks. It does not create the database yet; that happens on first
  deploy (or `work`/`db snapshot`).
- `remove`: stops/removes testbox/ingress, disconnects PostgreSQL and removes
  the app network, removes recorded app iteration images and the derived
  generated ingress config, and removes the app registration. Preserves
  databases, uploads volume, snapshots, and app `secrets.json` entry by default.
  `--purge` also drops dev/test databases, removes the uploads volume, deletes
  app snapshots, and removes the app secret entry; it requires `--yes`.
- `list`: prints slug, host port, LAN flag, and current iteration.

### `build`

```text
recens build SLUG
```

Reads the project's current `recens.json`, builds the `runtime` target from the
runtime context/dockerfile, tags `recens-<slug>:<iteration>`, labels the image
with installation/app/iteration, and records the iteration. Uses Podman build
cache. Does not change the current iteration.

Shows the 3-line progress block and logs phases/commands. Before building it
scans the build context, Dockerfile, and descriptor for present provider-key
values or recognized key patterns and refuses on a hit (reporting paths only).
After building it verifies the image config/history contains no present key and
removes/refuses the image on a hit. Provider keys are stripped from the build
and Podman child environment.

### `deploy` and `test`

```text
recens deploy SLUG [--iteration ID] [--fresh-db] [--no-smoke]
recens test SLUG [--iteration ID] [--no-smoke]
```

- `deploy` selects the named iteration or the newest built one.
- `test` is equivalent to deploy with a fresh test database.
- `--iteration` must name a recorded build.
- `--fresh-db` resets the test database (drop/create owned by the test role)
  and runs seed; otherwise retained test data is kept. Migrations run in both
  paths when configured.
- `--no-smoke` skips the descriptor's `database.smoke` command.
- A deploy snapshots the test database if a current iteration exists, stops the
  active testbox/ingress, runs migrations, starts the new testbox/ingress, checks
  health (app network, ingress edge if used, host loopback), runs smoke, and
  updates current/previous on success.
- On failure it stops the failed testbox, restores the snapshot if taken, and
  restarts the previous iteration. A first deployment has no previous to
  restart.
- Interrupted operations are recorded as `pending`; `up`, `deploy`, and
  `rollback` recover them.
- Progress uses the 3-line block and full steps/commands are logged. Before
  starting a testbox the descriptor is checked for secret material; provider
  keys are never included in testbox/ingress environments.

### `rollback`

```text
recens rollback SLUG [--iteration ID]
```

Targets the previous iteration by default, or the named retained iteration.
Takes a safety snapshot of current test data. If current and target
`schema_revision` differ, requires `snapshots/<slug>-pre-<current>.dump` and
restores it; otherwise keeps the database. Starts the target (with ingress if
needed), checks health/smoke, and swaps current/previous on success. Failure
restores the safety snapshot and current iteration.

### `db`

```text
recens db reset SLUG --yes
recens db snapshot SLUG [FILE]
recens db restore SLUG FILE --yes
```

- `reset`: stops the active testbox, drops/recreates the test database, runs
  migrate and seed from the current (or newest built) iteration, and restarts
  the current testbox. Requires `--yes`.
- `snapshot`: writes a compressed `pg_dump` to `FILE` or
  `state/snapshots/<slug>-manual-<epoch>.dump` (mode `0600`). Safe while running.
- `restore`: stops the active testbox, restores `FILE`, and restarts the current
  testbox. Requires `--yes`.
- Snapshot files for an app are pruned to the newest six when a deploy or
  rollback succeeds. Copy important snapshots elsewhere.

### `logs`

```text
recens logs SLUG [--ingress] [--no-follow]
```

Follows (default) or prints the testbox log; `--ingress` selects the ingress
container. Uses the recorded container ID.

### `prune`

```text
recens prune [--yes]
```

Without `--yes`, prints candidates only. With `--yes`, keeps the current
iteration plus the two newest other recorded iterations per app and removes
older images only if they carry this installation/app's labels and Podman can
remove them (not referenced by a container). Removed iteration records are
removed from the manifest. Never removes base images, volumes, networks, other
apps' images, or snapshots.

### `remove`

```text
recens remove [--purge --yes]
```

Must run on the host (refused inside the devbox).

- No `--purge`: stops/removes all testboxes/ingresses, devbox, and PostgreSQL;
  removes app/core networks and clears container/network records. Preserves
  volumes, images, app registrations, current iterations, snapshots, config,
  and secrets. `up` recreates containers against existing data.
- `--purge --yes`: additionally removes recorded volumes (PostgreSQL data,
  devbox opencode state volumes, app uploads), harness-owned images (iteration images and devbox
  image), snapshots, generated files, event logs, the manifest, and secrets, and
  cleans owned state directories/lock/empty state directory. Leaves config and
  pinned base images. Never touches unrelated resources.
- Without `--purge`, logs and other state are preserved.
- Both forms show the 3-line progress display and log steps/commands; global
  purge disables logging before deleting logs.

### `work`

```text
recens work SLUG [--model PROVIDER/MODEL]
```

From the host: requires at least one of `OPENROUTER_API_KEY`,
`MOONSHOT_API_KEY`, or `GEMINI_API_KEY` in the host environment; executes
opencode inside the devbox with `DATABASE_URL` set to the app's development
database and workdir `/projects/<app path>`. Only the present provider variable
names are forwarded through `podman exec --env NAME`; values stay in the client
process environment and are never written to config/state/logs/argv/images.
Provider keys exist only for that session. After the session, the project tree
is scanned and any leak is warned by path (no key value printed).

From inside the devbox, host provider keys are not visible; run `work` on the
host. If keys were explicitly placed in the devbox environment, `work` uses that
environment as before. Requires the running devbox. The devbox's opencode loads
the global harness rules file in every project.

See also [Configure provider API keys](user-guide.md#configure-provider-api-keys).

### `open`

```text
recens open [PATH] [--model PROVIDER/MODEL]
```

Opens opencode inside the devbox without a registered application and without
`DATABASE_URL`. With no `PATH`, uses the current working directory if it is
inside the configured projects root; running from outside the projects root
fails with an error. An explicit relative `PATH` is resolved from the projects
root, and any explicit `PATH` must resolve inside the projects root. Uses the
same host-env-only provider-key preflight, name-only forwarding, session-only
key handling, post-session leak scan, and session clipboard helper as `work`.
Requires the running devbox. `--model` is passed to opencode as `--model`;
without it opencode uses its provider/configured default. No fixed model is
pinned. OpenRouter models are only listed when `OPENROUTER_API_KEY` is present
in the opened session; launch from the host via `work`/`open` rather than a
plain devbox shell.

### `version`

Prints `recens-dev <version>` (currently `0.1.4`).

## Project descriptor: `recens.json`

The descriptor lives at the project root. All runtime context and Dockerfile
paths must resolve inside the project directory.

```json
{
  "schema": 1,
  "slug": "myapp",
  "runtime": {
    "dockerfile": "Containerfile",
    "context": ".",
    "target": "runtime",
    "port": 3000,
    "health": "/health",
    "user": "1000:1000",
    "memory": "512m",
    "cpus": "1.0",
    "uploads": false,
    "env": {"KEY": "value"}
  },
  "lan": {"enabled": false, "port": 18081},
  "database": {
    "required": true,
    "migrate": ["node", "db/migrate.js"],
    "seed": ["node", "db/seed.js"],
    "smoke": ["node", "db/smoke.js"],
    "schema_revision": "1"
  }
}
```

| Field | Default | Notes |
|---|---|---|
| `schema` | `1` | Must be `1`. |
| `slug` | required | `[a-z0-9][a-z0-9-]{0,31}`; immutable identity. |
| `runtime.dockerfile` | `Containerfile` | Relative to project root. |
| `runtime.context` | `.` | Relative to project root; inside project. |
| `runtime.target` | `runtime` | Build target used by `build`. |
| `runtime.port` | `3000` | Container-side listen port (1-65535). |
| `runtime.health` | `/health` | Must start with `/`. |
| `runtime.user` | `1000:1000` | User or `uid:gid`; root is rejected. |
| `runtime.memory` | `512m` | Passed to Podman `--memory`. |
| `runtime.cpus` | `1.0` | Passed to Podman `--cpus`. |
| `runtime.uploads` | `false` | Mounts a named volume at `/data/uploads`. |
| `runtime.env` | `{}` | String map of non-secret testbox env vars. |
| `lan.enabled` | `false` | Explicit LAN exposure. |
| `lan.port` | auto | Optional stable host port (1024-65535); auto from `port_range` if absent. |
| `database.required` | `false` | Accepted/validated; the harness currently provisions and injects dev/test databases for every registered app. |
| `database.migrate` | none | Non-empty argv list; run in a one-off runtime container with entrypoint override and test DB env. |
| `database.seed` | none | Same; run only on fresh/test DB paths. |
| `database.smoke` | none | Run inside the running testbox after health checks. |
| `database.schema_revision` | none | String recorded per iteration; used by rollback compatibility. |

The runtime image must contain whatever the migrate/seed/smoke commands need;
the harness does not mount source into those containers.

## Apps, iterations, and state

### Manifest (`manifest.json`)

Schema `1`:

```json
{
  "schema": 1,
  "installation_id": "<uuid>",
  "created_at": "UTC ISO time",
  "capability": {
    "mode": "direct|ingress|unknown",
    "detail": "...",
    "podman_server": "...",
    "probed_at": "UTC ISO time",
    "lan_address": "<host-lan-ip>"
  },
  "core": {
    "networks": {"devbox": {"id": "...", "name": "..."}, "edge": {...}},
    "containers": {"devbox": {...}, "postgres": {...}},
    "volumes": {
      "pgdata": {...},
      "devbox_config": {...},
      "devbox_chromium": {...},
      "devbox_data": {...},
      "devbox_cache": {...},
      "devbox_state_dir": {...}
    },
    "images": {"devbox": {"id": "...", "name": "recens-devbox-<inst8>:<hash>"}}
  },
  "apps": {
    "myapp": {
      "slug": "myapp",
      "path": "relative/path/under/projects-root",
      "port": 18081,
      "lan_enabled": true,
      "descriptor": {"schema": 1, "slug": "myapp", "...": "snapshot"},
      "db": {
        "dev_name": "recens_myapp_dev",
        "dev_role": "recens_myapp_dev",
        "test_name": "recens_myapp_test",
        "test_role": "recens_myapp_test"
      },
      "current_iteration": "20261230T120000Z-abcdef",
      "previous_iteration": "... or null",
      "iterations": {
        "20261230T120000Z-abcdef": {
          "id": "...",
          "image_id": "sha256:...",
          "image_tag": "recens-myapp:...",
          "git_revision": "... or null",
          "dirty": true,
          "schema_revision": "1",
          "created_at": "...",
          "status": "built|deployed",
          "deployed_at": "...",
          "descriptor": {}
        }
      },
      "resources": {
        "network": {"id": "...", "name": "..."},
        "testbox": {"id": "...", "name": "..."},
        "ingress": {"id": "...", "name": "..."},
        "uploads": {"id": "...", "name": "..."}
      },
      "pending": null
    }
  }
}
```

`pending` is non-null during a deploy/rollback and records the safety snapshot,
source and target iteration, and restore snapshot. Do not edit the manifest by
hand.

### Secrets (`secrets.json`)

Schema `1`, mode `0600`:

```json
{
  "schema": 1,
  "installation_id": "<same uuid>",
  "postgres_password": "<generated hex>",
  "apps": {
    "myapp": {
      "dev_password": "<generated hex>",
      "test_password": "<generated hex>"
    }
  }
}
```

Generated once. If the manifest exists but secrets are missing, commands refuse
instead of regenerating passwords. Back up/restore the file.

### Config (`config.json`)

```json
{
  "schema": 1,
  "projects_root": "/home/you/Projects",
  "lan_address": "<host-lan-ip>",
  "port_range": [18000, 18999]
}
```

Paths are host paths. Inside the devbox, `/projects` is the mounted projects
root and the host projects root is available as `RECENS_PROJECTS_ROOT`.

### Default paths

| Item | Default |
|---|---|
| Config | `$XDG_CONFIG_HOME/recens-dev/config.json` or `~/.config/recens-dev/config.json` |
| State | `$XDG_STATE_HOME/recens-dev` or `~/.local/state/recens-dev` |
| Projects root | `~/Projects` |
| Postgres data | state volume `recens-<inst8>-pgdata` |
| Launcher | `~/.local/bin/recens` (symlink to checkout; override with `RECENS_LAUNCHER_DIR`) |
| Devbox opencode config | state volume `recens-<inst8>-devbox-config` |
| Devbox Chromium profile | state volume `recens-<inst8>-devbox-chromium` |
| Devbox opencode data/session | state volume `recens-<inst8>-devbox-data` |
| Devbox opencode cache | state volume `recens-<inst8>-devbox-cache` |
| Devbox opencode state | state volume `recens-<inst8>-devbox-state` |
| Host clipboard sessions | `$XDG_RUNTIME_DIR/recens-dev/<inst8>/sessions` (override `RECENS_SESSION_ROOT`), mounted read-only at `/attachments` |
| Snapshots | `<state>/snapshots/` |
| Generated configs | `<state>/generated/` |
| Event logs | `<state>/logs/events.jsonl` (+ `.1`-`.3` backups, directory `0700`, files `0600`) |

Names use the first eight hex characters of the installation UUID:
`recens-<inst8>-devbox`, `recens-<inst8>-postgres`,
`recens-<inst8>-<slug>-testbox`, `recens-<inst8>-<slug>-ingress`,
`recens-<inst8>-<slug>-net`, `recens-<inst8>-devbox-net`,
`recens-<inst8>-edge-net`.

Ownership labels:

| Label | Meaning |
|---|---|
| `io.recens-dev.installation` | Installation UUID. |
| `io.recens-dev.app` | Application slug, where applicable. |
| `io.recens-dev.kind` | Resource kind (`devbox`, `postgres`, `testbox`, `ingress`, `network`, `image`, etc.). |
| `io.recens-dev.iteration` | Iteration ID on images/testboxes. |

## Environment variables

| Variable | Used by |
|---|---|
| `RECENS_CONFIG` | Default config file override. |
| `RECENS_STATE` | Default state directory override. |
| `RECENS_PROJECTS_ROOT` | Host projects root override. |
| `RECENS_LAN_ADDRESS` | LAN address override. |
| `RECENS_CLIENT_PROJECTS_ROOT` | Client-side projects root (set to `/projects` inside the devbox). |
| `RECENS_IN_DEVBOX` | Set to `1` by `up` when creating the devbox. |
| `RECENS_HOST_SOCKET` | Host-rootless socket path to mount (internal/nested-host use). |
| `RECENS_LAUNCHER_DIR` | Override the host launcher directory (default `~/.local/bin`). |
| `RECENS_SESSION_ROOT` | Override the host clipboard session/inbox root (mounted read-only at `/attachments`). |
| `RECENS_CLIPBOARD_SOCKET` | Set for an opencode exec session to the host helper socket; devbox clipboard shims use it. |
| `RECENS_PODMAN` | Explicit Podman/podman-remote client binary. |
| `CONTAINER_HOST` | Standard Podman remote socket URI. |
| `OPENROUTER_API_KEY`, `MOONSHOT_API_KEY`, `GEMINI_API_KEY` | Host-only provider keys. Read by `recens work`/`recens open` and forwarded by variable name into that opencode exec session; never stored, logged, or passed to images/builds/testboxes. Names only are shown by `doctor`. Set once per host shell session and reuse for every project. |

## Pinned images and versions

The image references live in `recens_dev/images.py` and are pinned by digest
where base images are used. Version tags are also included for readability.

| Purpose | Reference |
|---|---|
| Probe / host checks | `python:3.12-alpine` (digest pinned) |
| PostgreSQL | `postgres:17-alpine` (digest pinned) |
| Ingress | `nginx:1.27-alpine` (digest pinned) |
| Devbox base | `node:22-bookworm-slim` (digest pinned) |
| Sample app base | `node:22-alpine` (digest pinned) |
| Devbox podman client | static `podman-remote` v5.8.2, checksum verified |
| Devbox opencode | `opencode-ai@1.19.6` |
| Devbox MCPs | lockfile-pinned `chrome-devtools-mcp@1.17.0`, `postgres-mcp@1.0.4`, `@modelcontextprotocol/server-filesystem@2.5.0` |
| Sample dependency | `pg@8.13.1` |

Devbox skills (`engineering`, `ponytail`, `ui`), superpowers, and plugins are
vendored under `devbox/assets/` with their license/attribution files.

PostgreSQL major is `17`. The harness reads `PG_VERSION` from an existing data
volume and refuses to start a different major against it; an upgrade requires
an explicit dump/restore procedure and a new volume.

## Devbox contents and mounts

Image config: `/opt/opencode/opencode.json` (no fixed model; loads global
instructions `/opt/opencode/harness-rules.md`), harness rules at
`/opt/opencode/harness-rules.md`, config migration helper at
`/opt/opencode/recens-config-migrate.py`, skills under `/opt/opencode/skills`,
plugins under `/opt/opencode/plugins`, npm packages under
`/opt/opencode/node_modules`, CLI under `/opt/recens`, static `podman-remote` in
`/usr/bin`, Chromium at `/usr/bin/chromium`.
`/home/devbox/.config/opencode/opencode.json` is seeded from the image and
persisted in the devbox config volume. The seed sets `"default_agent": "plan"`,
uses opencode's `"plugin"` key (not `"plugins"`), with the four pinned plugins
(including `harness-approval.js`) and four skill roots, and sets managed
permissions: edit/write asks per path/session, bash uses a read-only allowlist
and asks otherwise, external directories outside `/projects` are denied, and
formatter is disabled. The filesystem MCP runs with `--read-only`. On container
start, migration additively adds the harness-rules instruction if absent,
normalizes legacy `"plugins"` into `"plugin"`, ensures the managed plugin, skill,
and permission entries are present (preserving user entries and `skills.urls`),
sets `default_agent` to `plan` when missing (preserving an explicit user
choice), removes only the old shipped default model
(`openrouter/deepseek/deepseek-v4-pro`) if still unchanged, and preserves
user-edited models/skills/instructions. The devbox container is recreated if its
old config still embeds provider env keys.

Mounts created by `up`:

| Host source | Container destination | Mode |
|---|---|---|
| projects root | `/projects` | rw |
| projects root (same absolute host path) | same host path | rw |
| devbox config volume | `/home/devbox/.config/opencode` | rw |
| devbox Chromium volume | `/home/devbox/.config/chromium` | rw |
| devbox data volume | `/home/devbox/.local/share/opencode` | rw |
| devbox cache volume | `/home/devbox/.cache` | rw |
| devbox state volume | `/home/devbox/.local/state` | rw |
| host clipboard sessions | `/attachments` | ro |
| state directory | same host path | rw |
| config directory | same host path | rw |
| host rootless Podman socket | `/run/podman/podman.sock` | rw |
| tmpfs | `/tmp` | rw (ephemeral) |

The devbox root filesystem is read-only. It uses `--userns=keep-id`, host
UID/GID, `--security-opt label=disable`, and `--security-opt no-new-privileges`;
it does not mount the host home directory. The devbox image also includes
clipboard shims (`/opt/recens/bin/xclip`, `/opt/recens/bin/wl-paste`) that proxy
to the session helper socket, and an `/opt/recens/bin/opencode` wrapper that
refuses to launch opencode outside the projects root.

## Optional toolboxes

`toolboxes/` contains placeholder documentation only for future on-demand
media/image/video and Android tool containers. Nothing there is built by `up`,
baked into the devbox image, or attached to testboxes. Future toolboxes must be
separate pinned/owned containers built only when required, with no default host
GUI/GPU/display/device passthrough.

## Event log

Location: `<state>/logs/events.jsonl`; directory mode `0700`, files `0600`.
JSON Lines records include `schema`, UTC `ts`, `run_id`, `seq`, `event`, `level`,
`command`, optional `app`/`iteration`, `status`, `duration_ms`, redacted
`message`, and `data` (e.g. redacted argv/exit code for commands). Events cover
CLI start/finish, step start/detail/end/fail, lifecycle actions, errors, and
every Podman/subprocess call. Input/SQL bytes and environment values are never
recorded; registered DB passwords and the three provider-key values are
redacted, as are URL credentials and secret-looking env assignments. Rotation
at 2 MiB keeps three backups (`.1` newest ... `.3`), under a file lock. Logging
is best-effort and warns once on failure without changing the command result.

## Testbox and ingress details

Testbox `podman run` properties:

- image by recorded image ID; `--pull=never`;
- network: app internal network only;
- `--read-only`, `--tmpfs /tmp:rw,size=64m`;
- `--user <descriptor user>`, `--cap-drop=ALL`, `--security-opt no-new-privileges`;
- `--memory`, `--cpus`;
- optional `uploads` volume at `/data/uploads:U`;
- env: descriptor `env`, injected `PORT`, injected `DATABASE_URL` (test role);
- direct mode: `-p 127.0.0.1:<host-port>:<internal-port>` and, if LAN enabled,
  `-p <lan-ip>:<host-port>:<internal-port>`;
- ingress mode: no published ports; the nginx container publishes loopback and
  LAN similarly and proxies fixed paths to the testbox internal port.

Ingress containers use `nginx:1.27-alpine` with generated config at
`<state>/generated/ingress-<slug>.conf`, `--sysctl net.ipv4.ip_forward=0`, and
join the app internal network plus the edge network.

## Tests

```bash
python3 tests/unit.py
python3 tests/integration.py [--root DIR] [--lan-address IPv4] [--keep]
```

`tests/integration.py` establishes a temporary installation (a root marker is
required before it cleans a root), uses real rootless Podman, and removes its
resources at the end. `--root` must be host-visible when the test is run from a
container with a host Podman socket. `--keep` leaves the test root for
inspection. `tests/unit.py` covers descriptor validation, image-major parsing, masking,
nginx config generation, labels, progress rendering, event-log rotation and
redaction, provider env sanitization, leak scans, rules file and config
migration. The integration test also checks sentinel provider keys never appear in
logs/state/containers/images/builds, that a leaked build context is refused,
that the initial `up` shows the guide link, and that app/global purge removes
state/snapshots/generated config/secrets/logs while non-purge preserves data.
