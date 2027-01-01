# recens-dev security model

`recens-dev` is a **per-user development harness** (one independent
installation per host user), not a hardened multi-tenant platform. This document
records the trust boundaries and the safety properties the implementation tries
to preserve. For design context see [PLAN.md](../PLAN.md); for operations see
[user-guide.md](user-guide.md).

## Trust boundaries

### Host user and rootless Podman

The harness runs as a normal host user using **rootless Podman**. It does not
require a root daemon and does not add the user to a privileged group. Any user
who can run rootless Podman can already manage that user's containers, volumes,
images, and networks; the harness is scoped to resources recorded in its
manifest and labelled with its installation ID.

### Devbox

The devbox mounts the host user's rootless Podman socket so opencode can build
images and deploy iterations. This grants the agent the host user's rootless
container authority. Treat the devbox, its skills/plugins, and the code it runs
as trusted development code.

- The devbox runs with a read-only root filesystem and a writable tmpfs
  `/tmp`. It mounts the projects root at `/projects` and at the same absolute
  host path, minimal opencode state volumes (config, data/session, cache,
  state), the harness state/config at their host paths, a read-only
  `/attachments` inbox, and the Podman socket.
- It does **not** mount the host home directory or a broad devbox home volume.
- It runs with the host UID/GID using `keep-id`, `--security-opt label=disable`,
  and `no-new-privileges`; the socket is mounted without relabelling it.
- A devbox `opencode` wrapper refuses to launch opencode outside `/projects` or
  the mounted host projects root. Opencode write/edit attempts ask the host
  user in the TUI per path for the current session only. Shell commands use a read-only allowlist and ask
  otherwise; the approval plugin rejects shell operators/paths outside the
  projects root for allowlisted commands, blanks provider keys in shell
  environments, and rejects edit targets outside the projects root. The
  filesystem MCP server is read-only and formatters are disabled. This is
  tool-level approval plus filesystem confinement, not kernel enforcement.
- The rootless Podman socket still grants the host user's rootless-container
  authority: opencode can ask Podman to mount host paths, so this is not a
  hostile-agent jail.
- Secrets are not baked into the image or repository. Provider keys are read
  from the host environment only by `recens work` and forwarded by variable name
  into that opencode exec session. The devbox container is created without
  provider keys and is recreated if an old container config embeds them.
- The devbox's opencode loads a baked global harness-rules instruction file in
  every project: keep secrets out of source/builds/logs/images, use the `recens`
  CLI, preserve isolation, do not commit/push without explicit user
  confirmation, and report leaks/failed migrations instead of bypassing
  safeguards.
- The state directory is mounted so the CLI can record iterations and deploy
  testboxes. It contains generated database passwords; the devbox is trusted
  with them. Event logs under `logs/` contain no secrets.

### Host clipboard bridge

`recens open`/`work` start a session-scoped host helper (no persistent daemon)
that exposes a private Unix socket to the devbox. The helper reads the host
clipboard using `wl-paste` (Wayland) or `xclip`/`xsel` (X11), and copies files
only when they appear in the host clipboard's file list/path text into a
per-session inbox mounted read-only at `/attachments`. The devbox cannot ask the
helper for arbitrary host paths.

- While a session is active, the devbox can read whatever the host user places
  on the host clipboard; do not copy secrets to the clipboard during a session.
- No host display server socket is mounted.
- Imported files are regular files only (symlinks/directories skipped),
  sanitized, limited to 25 MiB each and 10 per action, and removed when the
  session ends.
- Clipboard writes from the devbox are not supported.
- Host clipboard tools are optional; `doctor` reports whether one is available.

A strict host-driven mode without the Podman socket is not implemented.

### Testbox

The testbox is the untrusted application boundary.

- It receives no source mount and no host socket.
- It runs as a non-root user declared in `recens.json`, with a read-only rootfs,
  a writable `/tmp`, `--cap-drop=ALL`, `no-new-privileges`, and memory/CPU
  limits.
- It is attached only to its application's internal network. The testbox can
  reach PostgreSQL on that network and receive traffic through the ingress path,
  but it must not initiate connections to the internet, other LAN hosts, the
  devbox, or another application network.
- `up` probes the host behavior with disposable containers before recording
  `direct` publication or the ingress fallback. If direct publication lets a
  container egress, the ingress mode is required; if neither mode satisfies
  ingress + no-egress, `up` fails rather than publishing an unsafe testbox.
- In ingress mode the nginx container is a fixed reverse proxy for one
  application, joins the app internal network and the edge network, and disables
  IP forwarding in its namespace. It is not a general forward proxy.
- Application logs, turns, and test data in the testbox are not trusted
  production data.

## Network exposure

- Host ports are published only on `127.0.0.1` and the explicitly configured
  LAN IPv4 address. `0.0.0.0` is never used.
- LAN exposure is explicit per application and defaults to off.
- Each application has a stable host port, allocated/checked before deployment
  and reused across iterations so LAN bookmarks remain stable.
- PostgreSQL is never LAN-published and has no host port.
- The devbox does not publish ports. Management endpoints are not exposed.
- HTTP is the development protocol. TLS termination, public DNS, authentication,
  and a shared production ingress belong to the App Store, not this harness.
- `status` reports the current LAN URL. If the host's LAN address changes,
  `up --lan-address` re-probes and recreates running testboxes for the new
  binding.

## Firewall and host networking

The harness never changes the host firewall. `doctor` detects common firewall
tools and prints an example native rule; the operator applies it. Open only the
specific application host ports needed for LAN testing. Do not open PostgreSQL,
devbox, or management ports and do not disable the firewall.

Examples:

```bash
# firewalld
firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="<lan-cidr>" port port="<port>" protocol="tcp" accept' && firewall-cmd --reload

# ufw
ufw allow from <lan-cidr> to any port <port> proto tcp
```

The network capability probe runs with host-network probe containers to verify
loopback/LAN bindings and explicit address binding. External device/firewall
verification is still required on the physical LAN.

SELinux/AppArmor defaults are retained for testboxes and ingress. The devbox uses
`label=disable` explicitly for the socket/project mounts; this is a deliberate
trust decision, not a host-wide SELinux change.

## PostgreSQL

- One shared rootless PostgreSQL container, no host-published port.
- Joins the devbox network and each application's internal network; application
  networks remain separate.
- Each application has a development database/role and a test database/role.
  Roles cannot create databases or roles and are granted access to their own
  database; public connect is revoked.
- The testbox receives only the test role's `DATABASE_URL`. The development role
  is used by the devbox/`recens work`.
- The PostgreSQL superuser is used by the harness through `podman exec`; its
  password is generated once and stored in `secrets.json`. Do not publish the
  database or share the superuser credentials.
- The PostgreSQL major is recorded and checked against the data volume; a major
  change is refused rather than pulling a new major implicitly.
- Backups are the operator's responsibility: use `recens db snapshot` for test
  data and appropriate `pg_dump`/volume backups for development and long-term
  retention.

## Secrets

- Secrets live outside Git under the state directory:
  - `secrets.json` (database passwords, mode `0600`),
  - generated env/config files under `generated/`,
  - database snapshots under `snapshots/` (mode `0600`).
- The state directory is mode `0700`; config/secret files are restricted.
- Secrets are generated once. If the manifest exists but secrets are missing,
  commands refuse rather than silently regenerating credentials.
- Descriptors and project files must not contain secrets. `recens.json` is for
  non-secret runtime configuration; validation rejects provider keys/patterns in
  descriptors.
- Application test DB URLs are passed to the testbox as environment variables,
  visible to the host user and the container. Do not reuse this mechanism for
  production secrets.
- Back up `secrets.json` with the state if you need to restore an installation;
  do not commit it.

### Provider keys and leak controls

Only `OPENROUTER_API_KEY`, `MOONSHOT_API_KEY`, and `GEMINI_API_KEY` are
supported, and they are host-environment only:

- `recens up` and devbox creation never read or copy them. `recens work` and
  `recens open` require at least one key and forward present variable **names**
  (`podman exec --env NAME`); values stay in the client environment, never argv,
  container config/inspect, state, or logs. Variables exist only for that
  session and are not persisted or added to shell profiles.
- All non-`work` subprocesses (Podman build/deploy/test/db/logs, git, app runs)
  execute with those variables stripped from their environment. Testboxes,
  ingress, PostgreSQL, MIGRATE/seed one-offs, built images, and app builds never
  receive provider keys.
- Logging/errors redact exact key values and URL credentials; auth/session
  output is never captured into the event log. Event logs store provider names
  only.
- Before a build, the build context, Dockerfile, and descriptor are scanned for
  present key values and recognized provider-key patterns; a hit refuses the
  build and reports paths only. Built image config/history is re-checked and a
  hit removes the image. Deploy/rollback refuse descriptors containing key
  material.
- After `recens work`/`recens open`, the working tree is scanned and leaks are
  warned by path; `recens doctor` performs the same scan for registered apps.
  The harness does not edit project directories or Git hooks, so it cannot undo
  an arbitrary commit. If a key reaches a commit or push, rotate it immediately.
- **Residual risk:** opencode must hold the key in its process environment to
  call the provider. The approval plugin blanks provider variables in shell tool
  environments, but opencode's own process environment and arbitrary processes
  it spawns may still be able to read them. The controls prevent
  harness-generated leaks and block keys entering builds/images/testboxes/logs,
  but a malicious or mistaken agent can still write the key into a source file;
  the build guard and project scans detect this.
- The harness never commits or pushes. The devbox rules require explicit user
  confirmation before any commit, a meaningful message describing what was
  improved/updated/fixed, and leave pushing to the user.

### Harness event log

`<state>/logs/events.jsonl` records all CLI actions, steps, lifecycle decisions,
and subprocess calls (redacted argv, exit code, duration, bounded failure
detail). Directory mode `0700`, files `0600`, rotation 2 MiB × 3 backups, file
lock for concurrent invocations. Environment values, stdin/SQL bytes, and
secrets are never logged. `remove` preserves logs; `remove --purge` deletes
them with state. Logging failures warn once and never alter lifecycle results.

## Ownership, cleanup, and data safety

- The manifest records installation ID, apps, ports, iterations, database
  names/roles (not passwords), containers, networks, volumes, images, and the
  network capability.
- Harness resources carry ownership labels (`io.recens-dev.installation`,
  `.app`, `.kind`, `.iteration`).
- Operations resolve recorded IDs and verify label ownership. There is no
  name-pattern discovery or prefix cleanup.
- No host-wide image, volume, or container pruning is performed. `prune` only
  considers recorded iteration images for the matching installation/app and
  skips images still referenced by containers.
- Destructive operations require explicit flags:
  - `app remove --purge`, `db reset`, `db restore`, and `remove --purge` require
    `--yes`;
  - `prune` without `--yes` only previews.
- Deploy snapshots test data before migration and restores it on failure.
  Rollback refuses to run an old image against a differently versioned schema
  without the compatible pre-deploy snapshot.
- `remove` without `--purge` stops/removes containers and networks but keeps
  data volumes, images, registrations, snapshots, config, secrets, and event
  logs. `--purge` deletes owned volumes/images/state/logs and cleans owned state
  directories; always review before purging.
- `app remove --purge` additionally drops app databases/upload volume and
  deletes app snapshots and app secrets; plain `app remove` preserves them.
- Project source directories are never edited or deleted by the harness. Source
  history and protection are Git's responsibility.

## Supply chain and updates

- Base images are pinned by digest in `recens_dev/images.py`; the devbox
  downloads a pinned static `podman-remote` release with SHA-256 verification.
- opencode and MCP npm packages are pinned by version/lockfile; devbox skills
  and plugins are vendored under `devbox/assets/` with attribution/license files.
- No automatic skill updater, no runtime skill/plugin downloads, and no
  `latest`/`main` image dependencies.
- Image builds require network access for pinned packages/base layers on first
  build. Runtime operations do not fetch upstream code.
- Updates are explicit: change the pinned reference/lockfile, rebuild, and
  review the generated configuration/state. The harness does not self-update.

## Media/Android tools and toolboxes

The base devbox does not include Blender, GIMP, DaVinci Resolve, FFmpeg,
ImageMagick, Android SDK/NDK, GUI/GPU/display passthrough, or host-installed
productive applications. `toolboxes/` contains placeholders only and nothing
there is built by `up`. Future toolboxes must be separate pinned on-demand
containers with scoped ownership, never mounted into testboxes, and never granted
host home/GUI/GPU/device access without an explicit approved design.

## Out of scope

- Multi-user/multi-tenant isolation on one host.
- Production authentication, authorization, TLS, DNS, backups, or monitoring.
- Host package installation or host firewall mutation.
- Protecting against a malicious host user who owns the rootless Podman socket.
- Protecting against untrusted code run inside the devbox; the devbox has the
  host user's rootless-container authority.
