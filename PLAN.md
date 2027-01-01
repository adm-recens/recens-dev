# Development harness plan

## 1. Purpose

Build a simple local harness for developing many web applications. The
development loop is:

```text
edit source -> build runtime image -> deploy testbox -> test from LAN devices
    -> keep or roll back -> repeat
```

The harness must make that loop reliable while allowing mistakes. A broken
iteration, bad migration, failed deployment, or misconfigured LAN address must
not destroy source, working iterations, development data, or another
application's environment.

It is not a production platform. The App Store is a separate production product
built with this harness.

## 2. Goals

- One environment for developing multiple applications under the projects root.
- A containerized opencode workspace with pinned skills, MCP servers, plugins,
  and agents.
- A runtime-only testbox per application, independent of source and backend
  development files.
- A shared PostgreSQL container with isolated databases and roles.
- Stable LAN endpoints for testing from multiple connected devices.
- Immutable iterations with rollback.
- Explicit, safe database reset and migration behaviour.
- Scoped ownership and cleanup. No host-wide destructive operations.
- Portability based on Podman and OCI containers, verified first on Linux.

## 3. Non-goals for the first version

- No image registry. Local Podman images are sufficient on one host.
- No WAN exposure, public DNS, mDNS, or TLS termination in the harness.
- No automatic host firewall management. Report and offer the native rule.
- No per-iteration database. One test database per application until parallel
  tests require clones.
- No parallel or zero-downtime deployments. One active testbox per application.
- No custom orchestration daemon or HTTP control API.
- No runtime plugin or skill downloads. The devbox image carries pinned
  versions.
- No automatic harness self-update.
- No source backup system. Git remains the source history.
- No production authentication, catalogue, subscriptions, or routing in the
  harness.
- No host-wide image, volume, or container cleanup.
- No metrics or monitoring stack. Logs, health, status, and test output serve
  the development loop.

## 4. Runtime architecture

```text
host
├── project source root (~/Projects, mounted as /projects)
├── harness CLI and generated state
├── rootless Podman
│   ├── devbox
│   │   ├── opencode, skills, MCPs, plugins, agents
│   │   ├── project source mount
│   │   └── rootless Podman socket for build/deploy actions
│   ├── shared PostgreSQL container
│   │   ├── application development databases
│   │   └── application test databases
│   └── per application
│       ├── internal application network
│       │   ├── testbox runtime container
│       │   └── PostgreSQL attachment
│       └── LAN ingress on one explicit address and stable port
└── LAN devices connect only to the declared application ingress
```

### 4.1 Devbox

- One pinned devbox image per harness version.
- Contains opencode, Git, basic shell/Python tooling, and the pinned skills,
  MCP servers, plugins, and agents.
- Language-specific build and test toolchains live in application build/test
  images when practical. Do not turn the devbox into an image containing every
  enterprise runtime.
- Media/image/video/Android tools are not baked into the base devbox or built by
  `up`. Optional toolboxes are separate, pinned, on-demand containers with
  scoped ownership (see `toolboxes/README.md`); no host GUI/GPU/display/device
  passthrough by default.
- Runs with a read-only root filesystem and mounts the configured projects root
  read-write at `/projects` and at its same absolute host path, plus only the
  minimal opencode state volumes, harness state/config, a read-only
  `/attachments` clipboard inbox, and the rootless Podman socket. Do not mount
  the host home directory.
- Opencode write/edit attempts ask the host user in the TUI per path/session;
  shell commands use a read-only allowlist and ask otherwise; the filesystem
  MCP is read-only. This is tool-level approval plus filesystem confinement, not
  a hostile-agent jail (the Podman socket remains the host user's rootless
  container authority).
- Has access to the host rootless Podman socket so the agent can build images
  and manage its application testboxes. This is the host user's rootless
  container authority, not root. Record this trust boundary explicitly.
- May optionally run a strict mode without the socket later; that makes build
  and deployment host-driven and is not the default development loop.
- The runtime uses matched UID/GID for project and state access.
- Secrets are not baked into the image or placed in the repository.

### 4.2 Project registry

- Default project root is the host's `~/Projects` (container `/projects`);
  configurable.
- A project contains a small descriptor (`recens.json`) declaring its application
  identity and runtime contract.
- Applications are added explicitly to the harness. Discovery may list
  candidates but never deploys or enables them.
- Each registered application has a unique stable slug used for its image
  labels, container, network, database names, volume, and state record.
- The registry records the project path. Separate repositories and monorepos
  are both valid; one registered application maps to one project path.
- Missing paths, duplicate slugs, and port conflicts fail before any change.

### 4.3 Runtime image and testbox

- Applications are packaged as OCI images with a `runtime` build target. The
  harness builds that target; it does not run a development server from source.
- A static site may use Nginx, Caddy, or another static server as its runtime
  image. Node/Python/Go/Java applications run their application server. PHP may
  include Nginx/Apache and PHP-FPM. No extra web-server container is required
  by default.
- The runtime image contains only what the application needs to run. No build
  toolchain, development dependencies, source checkout, or project files are
  mounted at runtime.
- The testbox gets the image, application test environment, a writable `/tmp`,
  an optional application uploads volume, and its test database credentials.
  The root filesystem is read-only. The process runs as a non-root user. Add
  resource limits and a health check. No host socket or host filesystem mount.
- One active testbox per application by default. If an application genuinely
  needs a worker or separate frontend process, those are additional containers
  inside the same application network, not another exposed application.
- The testbox is replaceable. A deployment starts the selected image; rollback
  starts the previous image.

### 4.4 Incoming-only networking and LAN ingress

The testbox must be able to receive requests from devices and reach its test
database, but must not initiate connections to the internet, other LAN
addresses, the devbox, or other applications.

First validate rootless Podman's behaviour with an internal network and a
published host port:

- A LAN client can reach the application.
- The host can reach it on loopback.
- The application cannot reach an external address, another LAN host, the
  devbox, or another application network.
- PostgreSQL is reachable on the internal application network only.

If direct publication does not satisfy both ingress and no-egress, use one
small pinned ingress container per application:

```text
LAN address:port -> ingress container -> internal application network -> app
```

The ingress connects to the LAN-facing network and the application's internal
network. The application has no route through the ingress to other systems. The
ingress is a fixed reverse proxy for that single application, not a general
forward proxy. TLS, path routing, and a shared production gateway are out of
scope here.

LAN rules:

- Enable LAN exposure explicitly per application.
- Bind the selected LAN address; never `0.0.0.0`.
- Reserve a stable host port per application and detect collisions before
  deployment.
- Keep the port across iterations so device bookmarks still work.
- Print current LAN URLs in status. A laptop changing networks changes the
  address; the harness reports it.
- Check the host firewall and show the exact native rule. Do not silently open
  broad ranges or disable the firewall.
- PostgreSQL, the devbox, and management endpoints are never published.
- HTTP is the initial test protocol. Devices requiring HTTPS are a separate
  requirement, likely handled by a production-style ingress later.

### 4.5 Shared PostgreSQL

- One shared PostgreSQL OCI container run by rootless Podman. No Docker daemon
  is required. No host-published database port.
- Each application has:
  - a development database and role available to the devbox;
  - a test database and role available only to the testbox.
- Application roles own only their database and cannot create databases or
  roles. The testbox cannot connect to the development database or another
  application's test database.
- PostgreSQL joins each application's internal network and the devbox network.
  Application networks remain separate from one another.
- The PostgreSQL major is pinned and recorded (currently 17). A major change
  requires an explicit dump/restore and a new volume, never an implicit pull.
- Before deploying an iteration that retains test data, snapshot the test
  database. Restore it if health or smoke checks fail, then start the previous
  image. Automated tests use a reset test database from migrations and seed
  data.
- Record the schema revision alongside the iteration. Do not run an older image
  against a migrated database without restoring a compatible snapshot.

### 4.6 Images, iterations, and retention

Each build records at least:

- application slug;
- unique iteration identifier;
- source revision and whether the tree was dirty;
- runtime image ID/digest;
- database schema revision where applicable;
- creation time and previous/current status.

Builds use Podman's cache by default. Do not force `--no-cache` for every
iteration. No registry is involved: the built image stays in the host's
rootless image store.

Retain the current image and two previous images per application by default.
`prune` removes older images recorded as belonging to that application and no
longer referenced by a container. It never acts on images, volumes,
containers, or networks not owned by the harness. Build cache reclamation is a
separate explicit action.

## 5. State and ownership

Keep code, generated configuration, secrets, runtime state, and image storage
separate. The repository is not the installation or state directory.

- A harness manifest records installation identity, schema version, projects
  root, registered applications, ports, database names/roles (not passwords),
  current iteration, retained images, and managed resources.
- Containers, networks, volumes, and images created by the harness carry
  ownership labels for installation and application.
- Operations resolve resources from the manifest and labels. Never discover
  resources by matching names such as `testbox-*`.
- Removal of an application removes its recorded resources. A missing manifest
  means no automatic deletion; provide an explicit adoption workflow for
  existing unowned resources.
- Generated configuration lives in harness state, not in the product repository.
  Compose is not used; the CLI drives Podman directly.
- Secrets are generated or provided once, stored outside Git with restricted
  permissions, and referenced by path or secret mechanism. They are never
  regenerated or overwritten silently.
- State schema changes are explicit and versioned. A harness update never
  rewrites application configuration as a side effect.

## 6. Operations and command surface

Working command set:

- `up`: ensure the core devbox, PostgreSQL, and registered application
  configuration are running.
- `status`: show applications, current iteration, LAN URLs, health, and disk use.
- `doctor`: read-only checks for Podman, networking, firewall, DB, mounts,
  ownership, provider-key presence (names only), and project leak scans.
- `history`: show recent redacted harness event-log records.
- `app add/remove`: register or remove an application.
- `build`: build an application runtime image as a new iteration.
- `deploy` / `test`: replace the active testbox with an iteration, apply the
  chosen database policy, check health, and optionally run smoke tests.
- `rollback`: restore a retained iteration, with test-database snapshot
  handling when the schema changed.
- `db reset/snapshot/restore`: explicit application test-database operations.
- `logs`: follow an application testbox log.
- `prune`: scoped old-image cleanup.
- `remove`: stop and remove harness resources; data removal requires a separate
  explicit purge.
- `work <app>`: open opencode inside the devbox with the app development database.
- `open [PATH]`: open opencode inside the devbox without an application. With
  no `PATH`, use the current working directory if it is inside the configured
  projects root; otherwise error. Explicit relative paths resolve from the
  projects root and must resolve inside it.

No command silently changes credentials, application registrations, LAN
binding, or source. Destructive data operations require a preview and explicit
confirmation.

## 7. Iteration lifecycle

1. Register an application: slug, project path, runtime target, internal port,
   health path, database requirement, optional LAN exposure and port.
2. Build the `runtime` target into an immutable image and record the iteration.
3. Deploy:
   - fresh test database for automated tests, or snapshot retained test data;
   - stop the active testbox;
   - start the selected iteration on the application network;
   - wait for health and run configured smoke tests.
4. On success, mark the iteration current and keep the previous images.
5. On failure, stop the failed testbox, restore the test-database snapshot if
   one was taken, and start the previous image.
6. Remove replaced containers. Keep the retained images until explicit `prune`.
7. Removing an application stops its containers and removes its network and
   uploads volume according to the selected mode. Databases and data volumes
   are preserved unless purge is explicitly confirmed.

## 8. Portability and prerequisites

- The harness depends on rootless Podman and Python 3. Those provide the OS
  abstraction. Do not build another container-runtime abstraction.
- The CLI is one small Python 3 standard-library program. No daemon, database,
  or third-party CLI framework.
- The first verified target is Linux with rootless Podman. macOS and Windows
  must be tested through Podman machine before being called supported.
- The harness checks prerequisites through `doctor`. Per-OS prerequisite
  guidance comes after the core loop works; package installation is not part of
  the core.
- All paths flow from configuration; no host home directory assumptions beyond
  the configurable projects root.
- Firewall integration is a small per-OS adapter with preview. If a platform
  cannot be automated safely, print the required rule and verify what can be
  verified.

## 9. Production App Store boundary

The App Store is a separate production product developed with this harness.

- It is a normal registered application with its own source, runtime image,
  database, and production deployment.
- Its catalogue, users, authentication, subscriptions, links, and application
  records belong to the App Store, not to harness state.
- Development testboxes are not production records and are not imported.
- Production needs its own shared ingress, TLS, hostnames or path routing,
  authentication, backups, monitoring, and deployment pipeline.
- A production registry may be required when images move between build and
  production hosts. It is not part of the development loop.
- Keep application slugs stable so production routing can use them, but do not
  couple harness configuration to production routing.

## 10. Delivery milestones

### M0: Incoming-only LAN proof

Prove with disposable Podman resources that a rootless testbox can receive LAN
and loopback traffic while being unable to initiate traffic to the internet,
other LAN hosts, the devbox, or another application. Confirm PostgreSQL access
on the same internal path.

Exit: direct publication passes, or the per-app ingress fallback is proven and
chosen. Record firewall behaviour and address binding.

### M1: One application loop

Build a minimal devbox and CLI. Register one project under the projects root,
build its runtime target, run one testbox on an incoming-only network, reach it
from a LAN device and loopback, show logs/health, replace the iteration, and
remove the resources.

Exit: the source directory can be moved away after build and the testbox still
runs; a second device can reach the stable address; removal leaves unrelated
resources intact.

### M2: State, multiple applications, and ownership

Add the manifest, ownership labels, explicit app registry, generated
configuration, per-application networks/databases, scoped removal, and
`doctor`. Test two applications concurrently.

Exit: applications cannot reach each other's networks or databases; duplicate
ports/slugs fail before changes; no operation selects resources by name pattern.

### M3: Iterations, database safety, and retention

Add iteration records, retained images, rollback, test database reset and
snapshots, deploy failure recovery, and scoped prune.

Exit: a failed deployment restores the previous image and snapshot; a bad
migration affects only the test database; old image cleanup leaves other
applications and host images untouched; network loss during deployment is
recoverable.

### M4: Hardening and portability

Add non-root/read-only runtime defaults, resource limits, secret handling, log
and health checks, firewall checks, projects-root changes, and a second
supported OS through Podman machine.

Exit: the same loop passes on each claimed platform without a platform-specific
lifecycle path.

### Later: production App Store

Design and deploy the App Store only after the development loop is stable. It
gets its own production ingress, TLS, persistence, backup, and deployment
model.

## 11. Verification gates

Every feature needs the smallest runnable check that would fail if the feature
broke. Critical integration checks use real rootless Podman, not mocks.

Required cases:

- fresh setup from an empty state;
- repeated `up` and deploy are idempotent;
- LAN device and loopback reach the current iteration;
- the testbox cannot initiate outbound connections to the internet, another LAN
  host, the devbox, or another application;
- the testbox has no source mount and no host socket;
- the runtime image is built from the `runtime` target and starts without the
  project directory;
- test and development databases are isolated; another app's database is
  unreachable;
- a failed deploy restores the previous image and test-database snapshot;
- a successful deploy preserves the LAN address and port;
- unrelated containers, networks, volumes, and images survive install, deploy,
  prune, and remove;
- port conflict, duplicate slug, missing project, changed LAN address, and
  unreachable LAN port produce actionable failures;
- every destructive operation is scoped to recorded resources.

## 12. Resolved decisions

- Product: `recens-dev`; CLI: `recens`; descriptor: `recens.json`.
- Direct Podman; no Compose dependency, no image registry.
- LAN exposure is explicit per application, default off; stable high host port;
  loopback + selected LAN address only.
- Direct publication was verified on Linux (rootless Podman 6.1.3) and the
  per-app nginx ingress fallback is implemented. `up` probes the host and
  records the working mode; a host that cannot satisfy direct publication uses
  ingress.
- HTTP is the development protocol; HTTPS remains a separate requirement.
- Production App Store hostname/path routing model is deliberately deferred.
- User-facing progress is a plain numbered 3-line block (`Done`, `Now`, `Next`)
  on stderr; full CLI/action/subprocess detail goes to the rotated JSONL event
  log in state (`recens history`). Containers do not auto-start after reboot;
  `up` resumes stored installation state and data.
- Provider keys are host-environment only for OpenRouter, Moonshot, and Gemini,
  forwarded by variable name only into a `recens work`/`recens open` session,
  never persisted or passed to builds/testboxes. Leak guards scan build
  contexts/descriptors and refuse key material; `work`/`open`/`doctor` scan
  project files by path. Opencode starts in the built-in Plan agent by default
  (`default_agent: plan`), uses the provider default model, and loads baked
  global harness rules in every project. The rules require explicit
  confirmation before commits, meaningful commit messages, never pushing, and
  reporting leaks/failed migrations instead of bypassing safeguards.
- Per-user installations: each host user gets their own launcher
  (`~/.local/bin/recens`), config/state, rootless Podman, and devbox. `up`
  installs the launcher idempotently and never overwrites foreign paths.
- Host paste: a session-scoped host clipboard helper (no persistent daemon)
  serves text, PNG images, and file-list imports to opencode through devbox
  shims; imported files land in a read-only per-session inbox. No host display
  socket is mounted; clipboard writes are not supported.
- Opencode permissions: edit/write ask per path/session; bash uses a strict
  read-only allowlist and asks otherwise; external directories outside
  `/projects` are denied; filesystem MCP is read-only; formatters disabled.
  Approvals are per session and not persisted; `--auto` is never used.
