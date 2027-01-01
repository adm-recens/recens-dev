# Development harness — session context

This directory is the new repository for a local, multi-project development
harness. It is a fresh start. The previous LabPC repository at `/workspace` is
historical reference only; do not copy its scripts or inherit its scope.

The detailed product and implementation plan is in [PLAN.md](PLAN.md). Read it
before changing anything.

## Product intent

Build a hassle-free, secure development environment for developing many web
applications. The environment consists of:

- a containerized Podman devbox with opencode, pinned skills, MCP servers,
  plugins, and agents;
- a disposable testbox per application, running only a packaged runtime image;
- a shared PostgreSQL container with per-application development and test
  databases;
- LAN access so applications can be tested from phones and other connected
  devices;
- an explicit path from source to runtime image and from iteration to iteration.

The harness supports development; it is not itself a production system. The
planned production App Store is a separate product built with this harness. Its
catalogue, authentication, routing, and production data do not belong in the
harness.

## Confirmed constraints and decisions

- Projects live primarily under the host's `~/Projects` directory. This is
  mounted as `/projects` inside the devbox. The root is configurable.
- Applications are registered explicitly. Being present under the project root
  does not deploy an application.
- Testboxes are strictly incoming-only. They have no route to the internet,
  other LAN hosts, the devbox, or other applications.
- LAN access is required. Each application gets a stable host port, bound to an
  explicitly selected LAN address. Do not bind `0.0.0.0`.
- PostgreSQL is never LAN-published and never has a host port.
- No image registry in the development loop. Builds and testboxes share the
  host's rootless Podman image store.
- Every build is an immutable iteration image. Retain the current image and a
  small previous history; prune only harness-owned images.
- The source tree is never mounted into a testbox. Source protection is Git's
  responsibility; the harness must not edit or delete project directories.
- The devbox needs controlled access to rootless Podman so the agent can build
  and deploy iterations. This grants the host user's rootless-container
  authority. The testbox receives no host socket.
- One active testbox per application. Replacing it behind the same LAN port
  keeps device bookmarks stable.
- Each application has a separate development database and test database, with
  least-privilege roles. A failed iteration must not touch development data or
  another application's data.
- Retained test data is snapshotted before a migration and restored when a
  deployment fails. Automated tests may start with a fresh test database.
- One harness CLI (`recens`), Python 3 standard library, no daemon.
  Configuration is generated from recorded state; Compose is not used. The CLI
  drives rootless Podman directly.
- Harness-owned resources carry an installation/application identity. No
  name-pattern discovery, no host-wide pruning, no operations on unrecorded
  resources.
- Versions and skills are baked or pinned. No install-time fetching of upstream
  code, no `latest`/`main` dependencies, no automatic skill updater.
- The architecture is portable across hosts that provide rootless Podman and
  Python 3. Linux is the first verified target; macOS and Windows must be
  validated through Podman machine before being claimed as supported.
- The harness does not install Podman or manage host packages in its first
  milestone. `doctor` reports missing prerequisites.
- HTTP is sufficient for the initial LAN development loop. Production TLS,
  authentication, and a shared production ingress belong to the App Store
  deployment, not the testbox.
- End-user progress is a plain numbered 3-line display (`Done`, `Now`, `Next`)
  on stderr; full detail goes to the harness event log (`<state>/logs/`).
  Every CLI action, step, and subprocess is logged in redacted JSONL with
  rotation; `recens history` reads it.
- Provider keys are host-environment only (`OPENROUTER_API_KEY`,
  `MOONSHOT_API_KEY`, `GEMINI_API_KEY`), forwarded by variable name only for a
  `recens work`/`recens open` session; never persisted, logged, or passed to
  builds/testboxes. Build/deploy guards refuse leaked keys; `work`/`open` and
  `doctor` scan projects by path.
- opencode starts in the built-in Plan agent by default (`default_agent: plan`),
  uses the provider default model (no fixed model in config), and loads a baked
  global harness-rules file in every project. Media/image/video/Android tools
  are not baked into the devbox; `toolboxes/` contains placeholders for future
  on-demand separate pinned containers only. The rules require explicit
  user confirmation before commit, a meaningful commit message, never pushing,
  and stopping/reporting leaks/failed migrations instead of bypassing safeguards.

## Runtime shape

```text
LAN device -> host LAN address:stable port
                  |
                  v
            application ingress
                  |
                  v
        internal application network
             |                 |
             v                 v
       application          shared PostgreSQL
         testbox             test database

devbox -> host rootless Podman image store -> testbox
```

The ingress may be direct Podman port publication if an internal-network
container can receive published LAN traffic without gaining egress. This must be
proven first. If it cannot, use one small pinned ingress container per
application between the LAN network and the application's internal network.
Do not add a custom proxy before that test.

## Vocabulary

- **Harness:** the CLI, generated configuration, and lifecycle logic in this
  repository.
- **Devbox:** the container where opencode edits and tests projects.
- **Project:** a source directory under the projects root.
- **Application:** a registered project with a stable application slug.
- **Iteration:** one immutable build of an application image.
- **Testbox:** the running runtime container for one application iteration.
- **Ingress:** the LAN-facing path to an application testbox.
- **Test database:** the application-scoped database available to the testbox.
- **Development database:** the application-scoped database available to the
  devbox; isolated from the testbox.

## Lessons from the previous implementation

The old LabPC application failed because it accumulated overlapping promises
and unowned state. Do not repeat these:

- Do not mix install, update, configuration, migration, and repair in one
  command.
- Do not overwrite user configuration or application lists during updates.
- Do not record `latest`, `main`, or branch names in a reproducible lock.
- Do not mutate vendored upstream code during install or update.
- Do not delete by container, volume, image, or resource-name prefix. Act only
  on recorded resources with ownership labels.
- Never run host-wide Podman image pruning.
- Do not maintain hand-edited compose files for applications; generate them.
- Do not change PostgreSQL credentials or database identity implicitly.
- Do not ship a feature whose only acceptance check is shell linting.
- Do not rewrite the whole lifecycle without a tested vertical slice.
- Do not treat the source checkout as the installation directory or the state
  directory.
- Do not make the production application catalogue the harness state.

## Current status

Implementation exists in this directory:

- `recens` CLI (Python 3 standard library, version `0.1.4`) with `up`, `status`,
  `doctor`, `history`, `app`, `build`, `deploy`, `test`, `rollback`, `db`,
  `logs`, `prune`, `remove`, `work`, and `open`.
- 3-line progress display, JSONL event log with redaction/rotation, and
  `history` command; `up` resumes stored state after host reboot and prints the
  user guide link after initial setup.
- `recens open [PATH]` opens opencode without an application (optional
  `--model`); bare `open` uses cwd only when inside the configured projects root
  and errors otherwise; `work` also accepts `--model`. `up` installs a
  per-user `~/.local/bin/recens` launcher symlink (idempotent, foreign paths
  preserved); `doctor` checks it. `app remove --purge` and `remove --purge`
  clean app/state artifacts consistently.
- Devbox confinement: read-only rootfs, writable tmpfs `/tmp`, minimal opencode
  config/data/cache/state volumes, projects root at `/projects` and same host
  path, read-only `/attachments`, harness state/config, and rootless Podman
  socket; no broad home volume.
- Write approval: opencode edit/write asks the host user per path/session;
  bash uses a read-only allowlist and asks otherwise; approval plugin guards
  allowlisted commands/paths and blanks provider keys in shell environments;
  filesystem MCP is read-only; formatters disabled; no `--auto`.
- Host paste: session-scoped clipboard helper (no persistent daemon) + devbox
  shims for text/PNG/file-list import into read-only per-session inbox; host
  clipboard tools (`wl-paste`/`xclip`/`xsel`) reported by `doctor`; no host
  display socket; clipboard writes unsupported.
- `toolboxes/` placeholders document optional on-demand media/Android tool
  containers; nothing there is built by `up` or baked into the devbox.
- Host-env-only provider keys for OpenRouter/Moonshot/Gemini with session-only
  forwarding, build/deploy leak guards, post-`work`/`doctor` project scans, and
  baked global harness rules for every opencode project.
- `recens.json` project descriptor; per-app `runtime` builds; immutable
  iterations with retention and rollback.
- Pinned devbox image (opencode, vendored skills/plugins, MCP servers, static
  `podman-remote`) and shared PostgreSQL with per-app dev/test databases.
- `up` probes the host rootless Podman behaviour and records direct publication
  or the per-app pinned nginx ingress fallback.
- `tests/unit.py` and real-Podman `tests/integration.py` under `tests/`.
- User documentation: `README.md`, `docs/user-guide.md`, `docs/reference.md`,
  and `docs/security.md`.

The network capability probe runs during `up` and is recorded in the manifest.
All decisions below remain in force.

## Rules for future sessions

- Follow [PLAN.md](PLAN.md) and preserve its boundaries.
- Verify Podman behaviour before coding around assumptions.
- Build one vertical slice at a time with a small runnable check.
- Prefer deleting a requirement to adding a subsystem for it.
- Never add a feature without a clean-host acceptance case.
- Keep secrets out of Git; keep generated state out of the repository.
- Do not commit or push unless the user explicitly confirms. When asked to
  commit, write a meaningful message describing what was improved, updated, or
  fixed; never push - always leave pushing to the user.
- Never print or persist provider keys/secrets; keep generated state and logs
  out of the repository.
- Update this file and `PLAN.md` when a decision changes.
