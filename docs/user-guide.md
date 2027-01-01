# recens-dev user guide

This guide covers the whole day-to-day loop: preparing a host, starting the
harness, registering an application, building and deploying iterations, using
the devbox, managing databases, LAN access, rollback, cleanup, and
troubleshooting.

For the design boundaries see [PLAN.md](../PLAN.md). For exact command and
descriptor details see [reference.md](reference.md). For trust boundaries and
secret handling see [security.md](security.md).

## 1. How the pieces fit together

```text
LAN device -> host LAN address:stable port
                  |
                  v
        direct publication or per-app ingress
                  |
                  v
        internal application network
             |                    |
             v                    v
        application testbox   shared PostgreSQL
                                  (test DB)

devbox -> host rootless Podman socket -> host image store -> testbox
```

- The **harness** is the `recens` CLI plus state/config under your home
  directory. It runs on the host and can also run inside the devbox.
- The **devbox** is a rootless container where you run opencode. It sees
  `/projects` and has controlled access to the host's rootless Podman socket.
- An **application** is a project under the projects root that you registered
  explicitly. Being under `~/Projects` does not deploy anything.
- An **iteration** is an immutable runtime image built from the project's
  `runtime` target, plus a record of source revision, image ID, schema
  revision, and timestamps.
- A **testbox** is the disposable runtime container for one iteration. There
  is one active testbox per application.
- The **test database** belongs to the testbox. The **development database**
  is available to the devbox. They are separate databases with separate roles.
- `up` probes the host's rootless Podman networking once and records whether
  **direct publication** or the per-app **ingress** fallback is used.

The harness never edits or deletes project directories. Source protection is
Git's job.

## 2. Host preparation

Requirements:

- Linux with rootless Podman installed and usable by your user.
- Python 3.9 or newer.
- A non-loopback IPv4 LAN address.
- Network access for the first image pull/build (pinned base images, npm
  packages, static `podman-remote`). Baked images do not fetch upstream code at
  runtime.
- A phone, tablet, or second LAN machine for the external check.

The harness intentionally does **not** install Podman or host packages. If a
prerequisite is missing, `recens doctor` reports it with guidance.

Clone the repository and run the CLI from the checkout:

```bash
git clone https://github.com/adm-recens/recens-dev.git
cd recens-dev
./recens --version
```

On the first `./recens up` (on the host), the harness installs a symlink at
`~/.local/bin/recens` pointing at that checkout, so bare `recens` works from any
folder for that host user. If `~/.local/bin` is not on your `PATH`, add it (the
`up` output and `recens doctor` warn about this). Each user gets their own
launcher, config, state, rootless Podman installation, and devbox.

No daemon, Compose, registry, or system service is installed. State and
configuration live outside the checkout.

### Find your LAN address

`192.168.1.50` in examples is only a placeholder. Use the IPv4 address assigned
to your host's real LAN interface (Wi-Fi/Ethernet), not loopback, Docker,
Podman, or VM bridge addresses:

```bash
ip -4 -o addr show scope global
# or the default-route source address:
ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}'
```

Choose the address your phone or another LAN device can reach, for example
`192.168.1.50` on your own network. Pass it explicitly the first time:

```bash
LAN_IP=192.168.1.50   # replace with your host's LAN IPv4
./recens up --lan-address "$LAN_IP"
```

`up` saves the address in config and later commands reuse it. If DHCP changes
the address, rerun `./recens up --lan-address <new-ip>` (or reserve the address
for the host in your router). `./recens status` prints the active LAN address.
If you do not pass `--lan-address` and only one unambiguous address exists,
`up` can auto-detect it; explicit is recommended for the first run.

### Create the projects root and working directory

Projects must live under the configured projects root, default `~/Projects`.
The harness does not create project source files for you:

```bash
mkdir -p ~/Projects/myapp
```

To use a different root, create it and set `projects_root` in
`~/.config/recens-dev/config.json` before the first `up` (or pass
`--projects-root /path/to/projects` consistently on commands), then run
`./recens up`.

An application directory needs a `recens.json` descriptor and a `Containerfile`
(or Dockerfile) with a `runtime` target. The quickest way to try the loop is to
copy the fixture from the checkout:

```bash
cp -r examples/sampleapp ~/Projects/myapp
```

If you copy the fixture, either keep the slug `sampleapp` or edit the
directory's `recens.json` slug and rebuild/re-register accordingly. To start
from scratch, create `recens.json` (see §5) and your `Containerfile`/application
files in the directory.

### Configure provider API keys

The harness supports three providers for opencode. A key is only needed for
`recens work` / `recens open`; `up`, `build`, `deploy`, `test`, `db`, and
`prune` do not use provider keys. You need **one or more** of these variables in
the **host environment**:

| Provider | Environment variable |
|---|---|
| OpenRouter | `OPENROUTER_API_KEY` |
| Moonshot | `MOONSHOT_API_KEY` |
| Google Gemini | `GEMINI_API_KEY` |

Set the key for the current host shell session using your shell's export
command. A safer form avoids echoing the key or putting it in shell history:

```bash
read -rsp "OpenRouter API key: " OPENROUTER_API_KEY
echo
export OPENROUTER_API_KEY
```

Or, if you prefer plain assignment for a session (note that shells may save
this command in history):

```bash
export GEMINI_API_KEY="your-key-here"
# or: export MOONSHOT_API_KEY="your-key-here"
```

Exporting once in a shell session makes the key available to every project
session started from that shell (`recens work <any-app>` or `recens open`); it is
not configured per application. Keys are not persisted by the harness and are
not written to config, state, logs, images, project files, or `.env` files. If
you choose to persist a key yourself, use your shell profile or a secret
manager with appropriate file permissions; do not commit a profile or `.env`
containing keys. `./recens doctor` verifies which provider variables are
present by name only and never prints their values. If you use a new shell or
reboot, export the key again unless you persisted it. Never pass keys as CLI
flags to `recens`.

Model selection is separate from authentication: no fixed default model is
configured in the devbox, so opencode uses the provider/configured default and
you can change models freely with `/models`.

## 3. Start the harness: `recens up`

```bash
# Use your host's LAN IPv4, not the placeholder example.
LAN_IP=192.168.1.50   # replace with your host's LAN IPv4
./recens up --lan-address "$LAN_IP"
```

What `up` does:

1. Creates or loads config, installation ID, state, and generated secrets.
2. Validates rootless Podman and the LAN address.
3. Pulls the pinned Python, PostgreSQL, and nginx images when missing.
4. Runs the network capability probe with disposable containers and records
   `direct` or `ingress` in the manifest.
5. Creates the devbox network, edge network, PostgreSQL volume/container, and
   devbox image/container.
6. Starts the current testbox/ingress for registered applications that have a
   current iteration.
7. Writes the full step/command/error history to the event log.

While it runs, the terminal shows only three plain numbered lines: the last
completed action (`Done`), the current action (`Now`), and the next action or
concrete next command (`Next`). On a TTY the block updates in place; when output
is redirected, each step transition is printed plainly and the final 3-line
block is shown. On failure the block stays at the failed step with a recovery
command, followed by the redacted error detail. The full history, including
every Podman call and timing, is in the event log (see `recens history` below).

On a first-time installation with no apps registered, the final `Next` line is
`recens app add <path>` and the user guide link is printed beneath the block
so you can continue with:
https://github.com/adm-recens/recens-dev/blob/main/docs/user-guide.md

`up` is idempotent. If the devbox image tag changes because the checkout
changed, `up` rebuilds it and recreates the devbox container while keeping the
split opencode state volumes (and best-effort migrating legacy `devbox_home`
state once). If the Podman server version or LAN address changes, the
network capability is re-probed and running testboxes are recreated so their
host bindings match the new address/mode. `--reprobe` forces the probe.

### After a host reboot

State, data volumes, iteration images, config, and logs survive a reboot, but
containers do not start automatically (the harness installs no daemon or boot
service). Run the same `up` command again:

```bash
./recens up
# If DHCP assigned a new LAN address:
./recens up --lan-address <new-ip>
```

`up` resumes existing PostgreSQL/devbox containers and recreates running
testboxes/ingress from the recorded current iteration and ports. Application
test data, development data, devbox opencode state, and app registrations are preserved.
Then use `./recens status` or `./recens doctor`.

If there is more than one LAN address, or auto-detection is ambiguous, pass
`--lan-address`. The address is stored in config and used for later commands.
`up` can also be run from inside the devbox: it skips creating the devbox and
maintains PostgreSQL and the registered applications.

### First-run image build

The first `up` builds the devbox image. That needs network access because it
installs pinned Debian packages, Node/opencode, MCP npm packages, Chromium, and
the static `podman-remote` client, and pulls pinned base images. After the
images are cached, normal build/deploy operations do not fetch upstream code
unless a base layer is missing.

## 4. Firewall, LAN address, and external access

The harness never changes the host firewall. It reports the necessary native
rule in `doctor` (run it on the host for the best result). Replace `<port>` with
the app's host port from `./recens status` (18081 is an example) and
`<lan-cidr>` with your LAN subnet, for example `192.168.1.0/24`. Prefer rules
scoped to the LAN and the app port:

```bash
# firewalld (scoped rich rule; replace placeholders)
sudo firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="<lan-cidr>" port port="<port>" protocol="tcp" accept'
sudo firewall-cmd --reload

# ufw (replace placeholders)
sudo ufw allow from <lan-cidr> to any port <port> proto tcp
```

Only the application's declared host port should be opened. Do not open the
PostgreSQL port; it has no host port. Do not replace explicit app bindings with
`0.0.0.0`: the harness binds loopback and the selected LAN IPv4 only.

After an app is deployed, verify from a LAN device:

```bash
./recens status
# open http://<lan-ip>:<port>/<health-path>
```

If the address changes (laptop moves networks), run `up` again with the new
address; bindings are re-applied and status shows the new URL. If a LAN check
fails, see [Troubleshooting](#troubleshooting).

## 5. Register an application

An application needs a project directory inside the configured projects root
(default `~/Projects`) with a `recens.json` descriptor and a `Containerfile`
or Dockerfile containing a `runtime` build target.

Create the directory first (the harness does not scaffold source for you):

```bash
mkdir -p ~/Projects/myapp
# Quick start using the bundled fixture:
cp -r examples/sampleapp ~/Projects/myapp
```

A project directory looks like:

```text
~/Projects/myapp/
  recens.json      # application descriptor
  Containerfile    # runtime build target
  ...              # application source
```

If you copied `examples/sampleapp` and want your own slug, edit `recens.json`
in that directory. Then register the directory; `app add` only validates and
records an existing project.

Minimal descriptor:

```json
{
  "schema": 1,
  "slug": "myapp",
  "runtime": {
    "dockerfile": "Containerfile",
    "target": "runtime",
    "port": 3000,
    "health": "/health",
    "user": "1000:1000",
    "memory": "512m",
    "cpus": "1.0",
    "uploads": false
  },
  "lan": { "enabled": true },
  "database": {
    "required": true,
    "migrate": ["node", "db/migrate.js"],
    "seed": ["node", "db/seed.js"],
    "smoke": ["node", "db/smoke.js"],
    "schema_revision": "1"
  }
}
```

Register it:

```bash
./recens app add ~/Projects/myapp
# or from the projects root: ./recens app add myapp
```

Rules and behavior:

- The path must resolve inside the projects root.
- The slug must match `[a-z0-9][a-z0-9-]{0,31}` and be unique.
- `runtime.user` must not be root.
- The runtime context and Dockerfile must stay inside the project.
- The runtime `port` is the container-side port. Let `lan.enabled` decide LAN
  exposure; the descriptor's optional `lan.port` is the stable host port.
- If no host port is given, a free port in the configured range (default
  `18000-18999`) is reserved and stored. Conflicts are rejected before changes.
- `recens up` must have run once so the probe image is available for host port
  checks.
- `database.migrate`, `database.seed`, and `database.smoke` are command arrays.
  Migrate/seed run as one-off containers from the iteration image with that
  image's entrypoint overridden; smoke runs inside the running testbox.
- `database.schema_revision` is a string recorded with each iteration. It is
  used to decide whether rollback needs a compatible snapshot.
- `runtime.env` is an optional string-to-string map of non-secret environment
  variables for the testbox. `DATABASE_URL` and `PORT` are injected by the
  harness.
- `lan.enabled` defaults to false. Enable it explicitly per app.
- `runtime.uploads: true` mounts a named uploads volume at `/data/uploads`.

Do not put secrets in the descriptor or project files. The test database
credentials are generated by the harness; the devbox gets its own development
credentials.

## 6. Build, deploy, and test

### Build an iteration

```bash
./recens build myapp
```

The harness loads the descriptor from the project, builds the `runtime` target
with Podman cache (no forced `--no-cache`), labels the image with the
installation/app/iteration, and records:

- application slug and iteration ID;
- source Git revision and dirty flag (non-Git projects are recorded as
  revision `null`, dirty `true`);
- runtime image ID, tag, and recorded image digest;
- database schema revision;
- timestamp, descriptor snapshot, and status.

Images stay in the host's rootless image store; there is no registry. Like
`up`, build/deploy/test/rollback/db operations show the 3-line `Done / Now /
Next` progress block and write full step/command detail to the event log.

### Deploy retained data

```bash
./recens deploy myapp
# or a specific iteration:
./recens deploy myapp --iteration 20261230T120000Z-abcdef
```

Deployment with the default policy:

1. Ensures the app network, PostgreSQL attachment, databases/roles, and the
   uploads volume if configured.
2. If a current iteration exists, snapshots the test database to
   `state/snapshots/<slug>-pre-<new-iteration>.dump`.
3. Stops and removes the active testbox and ingress.
4. Runs `database.migrate` in a one-off container from the new image with the
   test database URL.
5. Starts the new testbox (and ingress if the host uses fallback mode).
6. Waits for health on the application network, through ingress if present, and
   on host loopback, then runs the smoke command if configured.
7. On success, marks the iteration current and keeps the previous pointer.
8. On failure, stops the failed testbox, restores the snapshot if one was
   taken, restarts the previous iteration, and exits non-zero.

A first deployment has no previous iteration and no seed unless you use
`test`/`--fresh-db`; migrations still run. The deploy command does not seed
retained test data.

### Test with a fresh test database

```bash
./recens test myapp
```

`test` is the automated-test path: it resets the test database (drop/create,
owned by the app test role), runs `database.migrate` and `database.seed`, starts
the iteration, checks health and smoke, and exits non-zero on failure. It
replaces the active testbox just like `deploy`. Use `--no-smoke` to skip the
smoke command.

### Successful deployment details

- Health checks run from a pinned probe container on the app's internal network;
  ingress mode additionally checks the ingress from the edge network; host
  loopback is checked from a host-network probe. An external phone check is
  still required for real LAN/firewall confirmation.
- The testbox is created with:
  - no source mount and no host socket;
  - non-root user from the descriptor;
  - read-only rootfs and a writable `/tmp`;
  - `--cap-drop=ALL` and `no-new-privileges`;
  - memory/CPU limits and the optional uploads volume;
  - only the test database URL and descriptor environment.
- The same host port is reused across iterations.
- The database URL uses the PostgreSQL container's address on the app network.
  Testboxes do not rely on external DNS.
- If a deploy is interrupted, the manifest records a `pending` operation. `up`,
  `deploy`, or `rollback` recovers by stopping partial containers, restoring the
  safety snapshot, and restarting the previous iteration.

### Inspect

```bash
./recens status
./recens logs myapp                 # follow testbox logs
./recens logs myapp --no-follow
./recens logs myapp --ingress       # ingress container logs
./recens doctor
```

`status` reports recorded/container state and URLs; it does not perform an HTTP
health request. Inside the devbox it also prints `devbox_url` using
`host.containers.internal` for browser/MCP access. `doctor` checks
prerequisites, provider-key presence by name, project leak scans, and state
permissions; it makes no config/resource changes but appends its own invocation
to the event log when state exists. Use `./recens deploy myapp` or
`curl http://127.0.0.1:<port><health>` for health, or `logs` for app failures.

## 7. Daily loop

Typical flow:

```bash
./recens work myapp     # open opencode in the devbox with the app's dev DB
# edit, build, test inside the devbox or from the host:
./recens build myapp
./recens test myapp
./recens status
```

Use `deploy` for retained test data and `test` for a clean teardown/rebuild.
A failed deploy/test restores the previous testbox and test data when a previous
iteration exists.
If you are happy with the result, keep the current iteration; if not, roll back.

### The devbox

The devbox image contains opencode, Git, Python, Chromium, `podman-remote`, the
`recens` CLI, the pinned skills/plugins, and MCP servers. It runs with a
read-only root filesystem and only these writable mounts:

- the configured projects root at `/projects` and at its same absolute host
  path (so host paths under `~/Projects` work when pasted);
- minimal named volumes for opencode config, data/session, cache, state, and
  the Chromium profile under `/home/devbox`;
- the harness state and config at their host paths;
- a read-only `/attachments` mount for host clipboard imports;
- the host rootless Podman socket at `/run/podman/podman.sock`.

It does not mount your host home directory. The container runs with the host
UID/GID and uses `keep-id` mapping. `/tmp` is an ephemeral tmpfs. The socket
gives it the host user's rootless-container authority; see
[security.md](security.md).

### Open the devbox

New opencode sessions start in the built-in **Plan** agent by default
(`default_agent: plan`). Write/edit attempts ask the host user in the opencode
TUI for the target file/path; approvals are per session and per path and are
not persisted across restarts. You can deny or switch agents in the picker.

With an application and its development database:

```bash
./recens work myapp
# optional explicit model:
# ./recens work myapp --model openrouter/deepseek/deepseek-v4.1-flash-1214
```

`work` ensures the app's development database exists, sets `DATABASE_URL` to
that database, and runs opencode in the project directory inside the devbox.
From inside the devbox, `recens work myapp` sets the same environment and runs
opencode directly in `/projects/<app-path>` when provider keys were placed in
that environment.

Without an application or a working directory (from any folder under the
projects root):

```bash
cd ~/Projects/myapp
recens open
# or from anywhere, with an explicit path relative to the projects root:
recens open myapp
# optional explicit model:
# recens open --model openrouter/deepseek/deepseek-v4.1-flash-1214
```

`open` starts opencode in the devbox without a registered app and without
`DATABASE_URL`. With no argument it uses the current working directory if it is
inside the configured projects root; running it from outside the projects root
fails with an error. An explicit relative path is resolved from the projects
root, and any explicit path must resolve inside that root. It uses the same
host-environment-only provider key forwarding and post-session leak scan as
`work`.

To get a shell in the devbox:

```bash
podman ps --filter label=io.recens-dev.kind=devbox
podman exec -it <devbox-container> bash
```

Provider keys are not forwarded into a plain shell. To run opencode with keys
from a shell, use `recens work <slug>` or `recens open` from the host, or
manually pass only the required variable name from the host, e.g.
`podman exec -it --env OPENROUTER_API_KEY <devbox-container> opencode` (this
bypasses harness logging, leak scanning, and host paste; prefer `recens open`).

### Write approval and shell commands

- Edit/write/patch attempts prompt the host user in the opencode TUI with the
  target path. Approvals last only for the current opencode session; restarting
  opencode asks again.
- Shell commands use a read-only allowlist (for example `git status/diff/log`,
  `ls`, `pwd`, `rg`, `grep`, `cat`, `head`, `tail`, `wc`). Everything else asks
  the host user. Shell operators (`;`, `&&`, `|`, redirection, substitution)
  are rejected with allowlisted commands, and allowlisted commands cannot read
  paths outside `/projects`/the projects root.
- The filesystem MCP server runs with `--read-only`; formatters are disabled.
  Never run `opencode --auto`; it bypasses approval prompts.
- Provider keys are blanked in shell command environments; the shell cannot
  print them via `env` or `printenv`.
- The devbox `opencode` wrapper refuses to start opencode outside `/projects`
  (or the mounted host projects root). This is tool-level approval plus devbox
  filesystem confinement. It is not a kernel sandbox: the rootless Podman
  socket still lets opencode ask Podman to mount host paths, as documented in
  [security.md](security.md).

### Paste text, images, PDFs, and files from the host

When `recens open` or `recens work` runs on the host, it starts a session-scoped
clipboard helper (no persistent daemon) and exposes a private Unix socket to the
devbox. The helper reads the host clipboard using `wl-paste` on Wayland or
`xclip`/`xsel` on X11; `recens doctor` reports whether a host clipboard tool is
available.

- **Text**: terminal bracketed paste works normally; opencode's clipboard paste
  reads host text through the bridge.
- **Images**: copy an image on the host and paste in opencode; the helper
  returns PNG bytes to opencode's attachment flow.
- **PDFs/images/files**: copy files in the host file manager (or copy their
  path as text) and paste in opencode. The helper copies regular files into a
  per-session inbox mounted read-only at `/attachments/<session>/inbox/` and
  returns that path. Images/PDF/SVG attach as context; other files can be read
  by the agent from the inbox path. Files are limited to 25 MiB each and 10 per
  clipboard action; symlinks and directories are skipped. The inbox is deleted
  when the session ends.
- **Drag and drop**: works for files under the projects root (mounted at the
  same host path) or inside the inbox; arbitrary host-path drag/drop is not
  supported—use file-manager copy + paste.
- The helper only exposes clipboard content; the devbox cannot ask it to read
  arbitrary host paths. While a session is active, the devbox can read whatever
  you place on the host clipboard. Clipboard writes from the devbox are not
  supported.
- Image/PDF attachments require a model that supports those inputs. Text paste
  works with any model.

### Provider keys, models, and harness rules

No provider API key is baked into the image or stored by the harness. Only three
providers are supported: OpenRouter, Moonshot, and Google Gemini. See
[Configure provider API keys](#configure-provider-api-keys) for exact export and
persistence instructions. In short: export one or more in the **host
environment** once per shell session, and `recens work` or `recens open` reuse
them for any project:

```bash
read -rsp "OpenRouter API key: " OPENROUTER_API_KEY && echo
export OPENROUTER_API_KEY
./recens work myapp
```

- `recens work` and `recens open` check that at least one key is present and
  forward only the present variable names into that opencode session; values
  stay in the host process environment. They are not written to config, state,
  logs, devbox config, images, or project files.
- `up` never reads or copies provider keys. All build, deploy, test, and other
  Podman commands strip them from child environments; testboxes never receive
  them. `recens work`/`open` running inside the devbox cannot see host keys;
  run them on the host.
- If no key is present, `work`/`open` exit with the export instruction instead
  of opening opencode. `doctor` reports which providers are present by name
  only and never prints values.
- A key exists only for the duration of that session; rebooting or not exporting
  it later means it is gone. The harness does not edit shell profiles.
- Before building, the harness refuses a build context or descriptor containing
  a present key value or a recognized provider-key pattern. After `work`/`open`
  and during `doctor`, project files are scanned and leaks are reported by path
  (rotate the key if it was committed or pushed).
- No fixed default model is configured in the devbox. opencode uses the
  provider/configured default; pick or change models freely with `/models`, or
  pass `--model provider/model` to `recens work`/`recens open`.

### Model selection and visibility

Model lists are provider-scoped. OpenRouter models (including
`openrouter/deepseek/deepseek-v4.1-flash-1214`) only appear when
`OPENROUTER_API_KEY` is present in the opencode session. Google Gemini and
Moonshot models behave the same way for their keys.

- Launch from the host with `./recens work <app>` or `./recens open`; running
  `opencode` from a plain devbox shell does not receive host provider keys.
- Confirm the provider is detected by name with `./recens doctor`.
- In opencode use `/models` and search for the model name. To select it
  directly, pass `--model`, for example:
  ```bash
  ./recens open --model openrouter/deepseek/deepseek-v4.1-flash-1214
  ./recens work myapp --model openrouter/deepseek/deepseek-v4.1-flash-1214
  ```
- Inside the devbox, `opencode models` lists available models. If the cached
  catalog looks stale, run `opencode models --refresh` inside the devbox (or
  restart opencode) and try again.
- No fixed model is pinned; without `--model` opencode uses the provider or
  configured default.

The baked global harness rules file (`/opt/opencode/harness-rules.md`) is loaded
into every opencode session in any project. It requires keeping secrets out of
source/builds/logs/images, using the `recens` CLI and respecting harness state
and isolation, not committing or pushing unless you explicitly confirm (and
never pushing for you), and reporting leaks or failed migrations/rollbacks
instead of bypassing safeguards.

opencode is configured with:

- the vendored skills under `/opt/opencode/skills`;
- plugins under `/opt/opencode/plugins` and the vendored `superpowers` package;
- filesystem MCP restricted to `/projects` and started with `--read-only`;
- PostgreSQL MCP using `{env:DATABASE_URL}` (so it uses the app's development
  database when launched through `recens work`);
- chrome-devtools MCP in headless mode using `/usr/bin/chromium` (the MCP
  server is started with `--executablePath /usr/bin/chromium`);
- managed permissions: edit/write asks the host user per path/session, shell
  commands use the read-only allowlist and ask otherwise, external directories
  outside `/projects` are denied, formatter is disabled, and the
  `harness-approval` plugin guards allowlisted commands and strips provider keys
  from shell environments.

### Seeing the app from the devbox

A LAN URL like `http://192.168.x.x:<port>` is for external devices. From inside
the devbox, use the host gateway name that Podman adds to the container:

```text
http://host.containers.internal:<host-port>/<health-or-app-path>
```

For example, when `status` (run inside the devbox) shows

```text
app sampleapp: ... url=http://<host-lan-ip>:18081 ... devbox_url=http://host.containers.internal:18081
```

the opencode chromium MCP can navigate to the `devbox_url` and take
snapshots/screenshots. `host.containers.internal` resolves to the host gateway
and reaches the harness-published loopback/LAN port from the devbox. This is a
development loop convenience only; testboxes still cannot initiate connections
to the devbox.

The current chrome-devtools configuration runs Chromium **headless**. It can
navigate, inspect the DOM/accessibility tree, evaluate scripts, inspect network
requests, and take screenshots through MCP tools. It does not provide a
continuous interactive "live view" browser window/stream; screenshots and
snapshots are the way opencode sees the page. A live VNC/noVNC or remote
interactive browser is not included by default.

## 8. PostgreSQL and data operations

One shared PostgreSQL 17 container runs rootless. It has **no host-published
port** and joins the devbox network plus each application's internal network.
Each application gets (for slug `myapp`):

- `recens_myapp_dev` database and `recens_myapp_dev` role, available on the
  devbox network;
- `recens_myapp_test` database and `recens_myapp_test` role, available only on
  the app network;
- roles can log in but cannot create databases or roles; each role owns its
  own database; public connect is revoked.

You normally never need the PostgreSQL superuser. The harness uses `podman
exec` for administration. Do not expose the PostgreSQL container on the network.

### Explicit test database commands

```bash
./recens db snapshot myapp
./recens db reset myapp --yes
./recens db restore myapp /path/to/snapshot.dump --yes
```

- `snapshot` writes a compressed `pg_dump` to `state/snapshots/` by default, or
  to the given file. It is safe while the testbox is running.
- `reset` requires `--yes`, stops the active testbox, drops and recreates the
  test database, runs the current (or latest built) iteration's migrate and seed
  commands, and reconciles/restarts the current testbox.
- `restore` requires `--yes`, stops the active testbox, restores the dump,
  recreates the test database, and restarts the current testbox.
- Automatic deploy/rollback snapshots and manual snapshots are pruned to the
  newest six files per app when a deploy or rollback completes. Copy snapshots
  outside the state directory if you need long-term retention.

### Rollback and schema changes

```bash
./recens rollback myapp
./recens rollback myapp --iteration <retained-iteration-id>
```

- Default target is the recorded previous iteration.
- If the current and target `schema_revision` values are equal, the test data is
  kept and the target image is started.
- If they differ, the harness requires `state/snapshots/<slug>-pre-<current>.dump`.
  If it is missing, rollback refuses instead of running an old image against a
  migrated database.
- A safety snapshot is taken before rollback; if the target fails health/smoke,
  the harness restores it and starts the current iteration again.
- Rollback does not run migrations or seeds.

### Development database

The devbox receives a development database URL through `recens work`. The
development database is separate from the testbox database and role.
`recens db ...` commands operate on the test database only.

## 9. LAN modes: direct publication and ingress

`up` records one mode per host installation:

- **direct** — the testbox is attached to an internal network and its container
  port is published explicitly on `127.0.0.1` and the configured LAN IPv4. The
  probe verifies both ingress paths and that the testbox has no egress route.
- **ingress** — one pinned nginx container per app joins the internal app
  network and an edge network. The ingress publishes loopback + LAN, has
  `ip_forward=0`, and is a fixed reverse proxy to that app only. The testbox
  itself publishes no host port.

The probe creates disposable resources using the same Podman server and removes
them. It checks:

- loopback and LAN reachability;
- explicit bindings only (no wildcard);
- blocked egress to public addresses, the host LAN, and the default gateway
  (the direct probe also checks another internal network);
- in fallback mode, that the ingress is not a general forward proxy.

If neither mode passes, `up` fails with the concrete reason instead of
publishing an unsafe testbox. Run `up --reprobe` after changing host networking
or Podman.

### LAN exposure per app

LAN exposure is explicit and defaults to off. Without LAN exposure, the testbox
still publishes on host loopback at its assigned port for local checking, but
does not bind the LAN address. Enable it in `recens.json`:

```json
"lan": { "enabled": true, "port": 18081 }
```

If `port` is omitted, the harness allocates a stable port from its configured
range. A port is checked for collisions before registration (and deployments
reuse the stored port). Status prints the URL using the configured LAN address
when LAN is enabled, otherwise `http://127.0.0.1:<port>`.

## 10. Iterations, retention, and pruning

- Iteration IDs are timestamp + random suffix. Image tags are
  `recens-<slug>:<iteration>`; containers run the immutable image ID.
- `prune` keeps the current iteration and the two newest other recorded
  iterations per app. It removes only older images carrying the matching
  installation and app labels, and only when Podman can remove them (not
  referenced by a container). It never removes base images, other apps' images,
  volumes, networks, or host-wide resources.
- Without `--yes`, `prune` only prints what it would remove.
- Snapshots are not removed by `prune`.
- Build cache is not cleaned by the harness; there is no host-wide prune
  action.

## 11. Removing things

### Remove one application

```bash
./recens app remove myapp
./recens app remove myapp --purge --yes
```

- `app remove` always removes the testbox/ingress containers, app network,
  recorded iteration images, and derived generated ingress config. Its
  databases, uploads volume, snapshots, and app credentials in `secrets.json`
  are preserved by default. The app registration is removed.
- With `--purge` and `--yes`: additionally drops the app's dev/test databases,
  removes its uploads volume, deletes `<state>/snapshots/<slug>-*.dump`, and
  removes the app's entry from `secrets.json`. Test data is gone.
- Other apps, the devbox, PostgreSQL, and unrelated resources are untouched.
- Project source directories are never touched.

### Stop/remove the installation resources

Run on the host, not inside the devbox:

```bash
./recens remove
./recens remove --purge --yes
```

- `remove` stops/removes containers and networks for the devbox, PostgreSQL, and
  apps, and clears those container/network records. It preserves volumes,
  images, app registrations, snapshots, config, secrets, and event logs. A later
  `up` recreates the containers and reattaches the existing data volumes.
- `remove --purge --yes` additionally removes recorded volumes (including
  PostgreSQL data and devbox opencode state volumes), harness-owned images, snapshots, generated
  configs, event logs, the manifest, and secrets, and cleans the state
  directories. It leaves the config file and pinned base images, and never
  touches unrelated containers/volumes/images.
- Both commands show the 3-line progress display and log their steps; global
  purge deletes the event log as part of purged state.
- Destructive purge commands require `--yes`. Review what will be removed first
  (`status`, `app list`, `prune` without `--yes`).

## 12. State, configuration, and secrets

Default locations (XDG overridable, or CLI flags):

```text
~/.config/recens-dev/config.json
~/.local/state/recens-dev/
  manifest.json      # installation id, apps, ports, iterations, resources, capability
  secrets.json       # generated database passwords, mode 0600
  generated/         # generated ingress configs
  snapshots/         # test-db dumps, mode 0600
  logs/              # event log, mode 0700; events.jsonl mode 0600
  .lock
```

- The repository is never used for state, generated config, or secrets.
- State directory is mode `0700`; secrets, snapshots, and event logs are `0600`
  (logs directory `0700`).
- `--config`, `--state`, `--projects-root`, and `--lan-address` (or environment
  variables) override paths/address for custom setups.
- The manifest records database names/roles, but not passwords.
- Secrets are generated once. If the manifest exists but secrets are missing,
  the harness refuses to regenerate credentials; restore them from backup.
- Containers, networks, volumes, and images carry
  `io.recens-dev.installation`, `io.recens-dev.app`,
  `io.recens-dev.kind`, and/or `io.recens-dev.iteration` labels. Cleanup uses
  the manifest's exact IDs and label ownership; there is no name-pattern
  deletion.
- To back up an installation, stop changes, copy the state directory and back up
  PostgreSQL with `pg_dump` (or stop the stack and copy the volume with Podman
  tooling). Do not edit `manifest.json` while the harness is running.

The `recens` CLI inside the devbox uses the same state/config through mounted
paths and the host Podman socket. The devbox container is created by the host
CLI (`up`), not by itself.

### Event log and history

Every CLI invocation records structured JSON Lines in
`<state>/logs/events.jsonl` (rotated at 2 MiB, keeping three backups): CLI
start/finish, progress steps and timings, lifecycle actions, and every Podman
command with redacted argv, exit status, duration, and bounded failure output.
Stdin/SQL and environment values are never logged. Known secret values are
redacted before writing. Logs survive reboot and `remove`; `remove --purge`
deletes them with the rest of the state.

```bash
./recens history --limit 50
./recens history --app myapp
./recens history --json --limit 20
```

`history` is the harness action log. `recens logs SLUG` remains the application
testbox/ingress container log. Logging failures warn once and never change the
outcome of the command.

## 13. Security summary

- Rootless Podman only; no root daemon.
- Devbox: socket access equals host user's rootless-container authority. Treat
  the devbox and its skills/plugins as trusted code. It does not mount host
  home; projects and state are explicit mounts.
- Testbox: incoming-only network; no source mount; no host socket; non-root;
  read-only rootfs; caps dropped; no new privileges; resource limits; only
  test-db credentials.
- PostgreSQL: no host port; app networks separated; per-app dev/test roles.
- LAN: explicit selected IPv4 and stable port; never `0.0.0.0`; firewall is
  never changed silently.
- Devbox browser access uses `host.containers.internal` to reach harness-published
  app ports; the testbox remains unable to initiate traffic to the devbox.
- Secrets: outside Git, restricted permissions, never printed by normal
  commands. Substitute application secrets at deploy time via your app's normal
  mechanism; do not put them in `recens.json`.
- Provider keys: host environment only, forwarded by name into one `recens work`
  or `recens open` session; stripped from builds/deploys/tests/testboxes; never
  persisted. Build/deploy guards refuse detected key material; `work`/`open` and
  `doctor` scan projects and warn by path. The agent itself still runs with the
  key in process memory, so rotate immediately if a leak is ever written or
  pushed.
- See [security.md](security.md) for detail.

## 14. Verification and development

Run the checks on a host with rootless Podman:

```bash
python3 tests/unit.py
./recens doctor
python3 tests/integration.py --lan-address <host-lan-ip>
# When run from a container with a host Podman socket, pass a host-visible root:
# python3 tests/integration.py --root <host-visible-dir> --lan-address <host-lan-ip>
```

`tests/integration.py` creates a temporary installation and cleans it up. It:

- runs `up` with a fresh installation and starts a devbox/PostgreSQL;
- checks launcher creation, read-only devbox rootfs/mounts, opencode
  permissions/read-only MCP, and `open` outside the projects root refusal;
- registers, builds, and tests two sample applications;
- checks loopback/LAN health and seeded data;
- checks no source/socket mount, read-only rootfs, non-root testbox;
- probes no-egress from the app network to internet, host LAN, devbox, another
  testbox, another app's PostgreSQL address, and gateway;
- verifies test-role/dev-database/cross-app database denial;
- forces a failing deployment and verifies previous image + snapshot restore;
- builds extra iterations, previews/prunes, and checks other apps' images stay;
- verifies the 3-line progress output, guide link, and event log/history,
  including redacted sentinel provider keys and leak-scan/build refusal;
- checks `work`/`open` no-key preflight, app purge cleanup (snapshots, generated
  config, secrets), removes an app, removes core resources while preserving
  data, verifies an unrelated container survives, then purges (including event
  logs/state directories).

The integration test expects a real rootless Podman server and does not use
mocks. External LAN access from a separate phone/device must be checked
manually; host-network loopback/LAN checks in `doctor`/deploy are not a
substitute for firewall verification.

## 15. Troubleshooting

| Symptom | Things to check |
|---|---|
| `no 'podman' or 'podman-remote' binary` | Install rootless Podman on the host; the harness does not install host packages. |
| `Podman is not rootless` | Run as a normal user with a working rootless Podman setup; do not use root. |
| `could not determine ... LAN address` | Pass `--lan-address <ip>` on the host; verify the address is assigned and reachable on the LAN. |
| `LAN health failed` / phone cannot connect | Check `status` URL and port; check host firewall rule (`doctor`); verify direct vs ingress mode; verify the LAN address still exists. |
| `network capability has not been probed` | Run `./recens up` (or `up --reprobe`). |
| `app add` fails with port in use | Choose a free port in `lan.port`, or let the harness allocate; run `up` once so the probe image exists. |
| `project must live under the projects root` | Create the directory inside `~/Projects` (or your configured root) and pass its path or relative name. |
| `descriptor ...` errors | Validate `recens.json` against [reference.md](reference.md); fix the field before re-running. |
| `runtime user must not be root` | Set `runtime.user` to a non-root user (for example `1000:1000`) and ensure the image runs as that user. |
| `health check failed` | Run `./recens logs <slug>` and `./recens deploy <slug>`; check the health path/port, migrations, DB URL, and app logs. A failed deploy automatically rolls back. |
| `pending` app in status | A deploy was interrupted. Run `./recens up` (or deploy/rollback) to recover the previous iteration. |
| `secrets ... missing` | Restore `secrets.json` from backup; do not regenerate passwords for an existing PostgreSQL volume. |
| `PostgreSQL data volume is major ...` | The pinned PG major changed against an existing volume. Back up, create a new volume, and restore explicitly. |
| `remove` inside devbox errors | Run `remove` / `remove --purge` on the host, not inside the devbox. |
| `opencode` asks for auth / `work` or `open` says no provider key | Follow [Configure provider API keys](#configure-provider-api-keys): export `OPENROUTER_API_KEY`, `MOONSHOT_API_KEY`, or `GEMINI_API_KEY` in the host environment and run from the host. |
| Cannot connect from phone / wrong LAN address | Run `ip -4 -o addr show scope global`, pass `./recens up --lan-address <host-lan-ip>`, verify the address is assigned and reachable, and open only the app port in the firewall. |
| Skills/plugins not found in opencode | Run `./recens up` so the devbox image/config migration updates the devbox-home config and legacy `plugins` key, then verify with `opencode debug config` inside the devbox (`plugin` should list 4 entries and `skills.paths` the 4 managed roots). |
| `recens: command not found` outside the checkout | Run `./recens up` once from the checkout to install `~/.local/bin/recens`, and ensure `~/.local/bin` is on `PATH` (`./recens doctor` reports it). |
| `recens open` says working directory must be inside projects root | Run it from a folder under the configured projects root, or pass a path relative to the projects root (for example `recens open myapp`). |
| Write/edit or shell command is asking for approval | Approve or deny in the opencode TUI; approvals are per session/per path. Allowlisted shell commands must be a single command without shell operators and with paths under `/projects`. |
| Cannot paste image/file from host | Install `wl-paste` (Wayland) or `xclip`/`xsel` (X11) on the host and run `recens doctor`; copy the image/file on the host, then paste in opencode. Drag/drop works only for files under the projects root or inbox. |
| `devbox root filesystem is writable` in doctor | Run `recens up` on the host to recreate the devbox with the read-only configuration. |
| Model missing from opencode model list | Confirm its provider key is present (`./recens doctor`), launch via `./recens work`/`./recens open` from the host (not a plain devbox shell), search `/models`, and run `opencode models --refresh` inside the devbox if the catalog is cached/stale. OpenRouter models only appear when `OPENROUTER_API_KEY` is in the session. |
| `secret scan detected provider key material` | Remove the file/content, do not commit it, and rotate the key if it was committed or pushed. `./recens history` shows the command; `./recens doctor` scans registered project trees. |
| Need to see what `recens` did or why it failed | Run `./recens history --limit 50` (or `--json`); logs are under `<state>/logs/`. |
| `work` cannot find app | Run `./recens app add` and `./recens up` first; app must be registered and devbox running. |
| Missing image after cleanup | Base/pinned images are shared; if you purge harness images, a later `up`/`build` re-pulls/rebuilds pinned images as needed. |

## 16. Known limitations and boundaries

- Linux with rootless Podman is the supported/verified target; macOS and Windows
  are not claimed.
- Containers do not auto-start after a host reboot; run `./recens up` to resume
  the stored installation.
- HTTP only for the development loop; no TLS termination, public DNS, or shared
  production ingress in the harness.
- One active testbox per application; no parallel/zero-downtime deployments.
- One test database per app; no per-iteration database clones.
- PostgreSQL major upgrades are not automated; the harness refuses an implicit
  major change.
- Firewall rules are reported, not applied.
- No source backup; use Git.
- No image registry in the development loop; images live in the host rootless
  store.
- Media/image/video/Android toolchains (Blender, GIMP, DaVinci Resolve, FFmpeg,
  ImageMagick, Android SDK/NDK, GUI/GPU/display/device passthrough) are not
  installed in the base devbox. `toolboxes/` contains placeholders only; future
  toolboxes are separate on-demand pinned containers, not built by `up`.
- The devbox trusts the host rootless Podman socket by design; a strict
  host-driven mode without the socket is not implemented.
- No production App Store catalogue, authentication, subscriptions, or routing
  in this repository.
