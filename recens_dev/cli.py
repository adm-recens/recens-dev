from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import USER_GUIDE_URL, __version__, eventlog, images, progress, providers, redaction
from .apps import add_app, remove_app
from .build import build_iteration, latest_iteration, prune_images
from .config import config_paths, ensure_config, load_config, save_config
from .database import (
    drop_app_databases,
    ensure_app_databases,
    restore_test_database,
    snapshot_test_database,
)
from .deploy import (
    _lan_address,
    deploy_iteration,
    prepare_app,
    reconcile_apps,
    reset_test_db,
    rollback_iteration,
    stop_active,
)
from .devbox import devbox_image_tag, ensure_devbox, ensure_devbox_image, open_session, work
from .doctor import run_doctor
from .launcher import (
    LAUNCHER_CREATED,
    LAUNCHER_FOREIGN,
    ensure_launcher,
    launcher_on_path,
)
from .ingress import probe_capability
from .network import (
    detect_lan_address,
    ensure_core_networks,
)
from .podman import Podman
from .state import (
    get_app as state_get_app,
    init_state,
    labels,
    load_manifest,
    load_secrets,
    locked,
    save_manifest,
    save_secrets,
    set_resource,
)
from .util import RecensError, ensure_dir, read_json


def _add_common(parser: argparse.ArgumentParser, suppress: bool = False) -> None:
    kw = {"default": argparse.SUPPRESS} if suppress else {}
    parser.add_argument("--config", **kw, help="path to recens-dev config.json")
    parser.add_argument("--state", **kw, help="path to recens-dev state directory")
    parser.add_argument("--projects-root", **kw, help="host path of the projects root")
    parser.add_argument("--lan-address", **kw, help="explicit host LAN IPv4 address")
    parser.add_argument("--yes", action="store_true", **kw, help="confirm destructive operations")


def _paths(args: argparse.Namespace):
    return config_paths(
        config=getattr(args, "config", None),
        state=getattr(args, "state", None),
        projects_root=getattr(args, "projects_root", None),
        lan_address=getattr(args, "lan_address", None),
    )


def _load(paths):
    manifest = load_manifest(paths)
    secrets = load_secrets(paths)
    return manifest, secrets


def _command_name(args: argparse.Namespace) -> str:
    command = getattr(args, "command", "recens")
    if command in ("app", "db"):
        sub = getattr(args, f"{command}_command", None)
        if sub:
            return f"{command} {sub}"
    return str(command)


def _recovery_hint(args: argparse.Namespace) -> str:
    command = getattr(args, "command", "")
    slug = getattr(args, "slug", None)
    if command == "up":
        return "recens up"
    if command == "open":
        return "recens open"
    if command in ("build", "deploy", "test", "rollback", "work", "logs") and slug:
        return f"recens {command} {slug}"
    if command == "db" and getattr(args, "db_command", None) == "snapshot":
        return "recens db snapshot <slug>"
    if command == "db" and slug:
        return f"recens db {getattr(args, 'db_command', '<command>')} {slug} --yes"
    if command == "app":
        return "Fix the error above and rerun 'recens app ...'"
    return "Fix the error above and rerun the command"


def _advance(p: progress.Progress, index: int, text: str) -> None:
    if p.finished:
        return
    if p.index != index:
        p.begin(index, text)
    else:
        p.detail(text)


def _short_image(ref: str) -> str:
    return ref.rsplit("/", 1)[-1].split("@", 1)[0]


def _mode_label(mode: Optional[str]) -> str:
    if mode == "direct":
        return "direct port publication"
    if mode == "ingress":
        return "nginx ingress fallback"
    return str(mode or "unknown")


def _status_text(paths, manifest: Dict[str, Any], podman: Optional[Podman] = None) -> str:
    lines: List[str] = []
    lines.append(f"installation: {manifest.get('installation_id')}")
    cap = manifest.get("capability") or {}
    lines.append(f"ingress mode: {cap.get('mode', 'unknown')}")
    if paths.lan_address:
        lines.append(f"LAN address: {paths.lan_address}")
    else:
        lines.append("LAN address: (not configured)")
    core = manifest.get("core", {})
    if podman:
        for key in ("devbox", "postgres"):
            item = core.get("containers", {}).get(key)
            if item and podman.exists("container", item.get("id", "")):
                state = "running" if podman.container_running(item["id"]) else "stopped"
            else:
                state = "missing"
            lines.append(f"{key}: {state}")
    apps = manifest.get("apps", {})
    if not apps:
        lines.append("applications: (none)")
    for slug, app in apps.items():
        current = app.get("current_iteration")
        state = "not-deployed"
        if app.get("pending"):
            state = "pending-recovery"
        elif podman and current:
            item = app.get("resources", {}).get("testbox")
            if item and podman.exists("container", item.get("id", "")):
                state = "running" if podman.container_running(item["id"]) else "stopped"
        if app.get("lan_enabled") and paths.lan_address:
            url = f"http://{paths.lan_address}:{app['port']}"
        else:
            url = f"http://127.0.0.1:{app['port']}"
        line = f"app {slug}: iteration={current or '-'} state={state} url={url} lan={'on' if app.get('lan_enabled') else 'off'}"
        if paths.in_devbox and current:
            line += f" devbox_url=http://host.containers.internal:{app['port']}"
        lines.append(line)
    return "\n".join(lines)


def cmd_up(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        p = progress.Progress(
            [
                "Loading configuration and harness state",
                "Checking rootless Podman",
                "Checking pinned images",
                "Checking network capability",
                "Starting PostgreSQL",
                "Preparing devbox",
                "Installing launcher",
                "Reconciling registered applications",
            ],
            past="recens up started",
        )
        had_state = paths.manifest_file.exists()
        p.begin(0, "Loading configuration and harness state")
        config = ensure_config(paths)
        paths.ensure_state_dirs()
        manifest = init_state(paths)
        secrets = load_secrets(paths)
        if had_state:
            p.detail("Resuming existing installation (configuration, state, and secrets ready)")
        else:
            p.detail("Configuration, installation state, and secrets created")

        p.begin(1, "Checking rootless Podman")
        podman = Podman()
        if not podman.rootless():
            raise RecensError("Podman is not rootless; refusing to run the harness")
        lan = detect_lan_address(paths, getattr(args, "lan_address", None) or config.get("lan_address"))
        paths.lan_address = lan
        if config.get("lan_address") != lan:
            config["lan_address"] = lan
            save_config(paths, config)
        p.detail(f"Rootless Podman is ready; LAN address is {lan}")

        p.begin(2, "Checking pinned images")
        missing = [ref for ref in images.REQUIRED_IMAGES if not podman.image_id(ref)]
        if not missing:
            p.detail("Pinned Python, PostgreSQL, and nginx images are present")
        else:
            for index, ref in enumerate(missing, start=1):
                p.detail(
                    f"Pulling {_short_image(ref)} ({index}/{len(missing)}); "
                    "first run can take a few minutes"
                )
                podman.ensure_image(ref)
            p.detail("Pinned images are ready")
        server = podman.server_version()
        cap = manifest.setdefault("capability", {})
        previous_mode = cap.get("mode")
        previous_lan = cap.get("lan_address")
        need_probe = (
            bool(getattr(args, "reprobe", False))
            or cap.get("mode") not in ("direct", "ingress")
            or cap.get("lan_address") != lan
            or cap.get("podman_server") != server
        )

        p.begin(3, "Checking network capability")
        if need_probe:
            p.detail(
                "Testing LAN access with a disposable container "
                "(direct publication if possible, otherwise nginx ingress)"
            )
            mode, detail = probe_capability(paths, manifest, podman, lan)
            cap.update(
                {
                    "mode": mode,
                    "detail": detail,
                    "podman_server": server,
                    "probed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "lan_address": lan,
                }
            )
            save_manifest(paths, manifest)
            p.detail(f"Network capability recorded: {_mode_label(mode)}")
        else:
            p.detail(f"Using recorded network capability: {_mode_label(cap.get('mode'))}")

        p.begin(4, "Starting PostgreSQL")
        devbox_net, _edge = ensure_core_networks(podman, manifest)
        from .database import ensure_postgres

        ensure_postgres(paths, manifest, secrets, podman, devbox_net)
        p.detail("PostgreSQL is ready")

        p.begin(5, "Preparing devbox")
        if not paths.in_devbox:
            if not podman.image_id(devbox_image_tag(manifest)):
                p.detail(
                    "Building devbox image (first run installs packages; "
                    "this can take several minutes)"
                )
            else:
                p.detail("Starting devbox container")
            ensure_devbox(paths, manifest, podman)
            p.detail("Devbox is ready")
        else:
            p.detail("Running inside the devbox; devbox container is managed by the host")

        p.begin(6, "Installing launcher")
        if not paths.in_devbox:
            result = ensure_launcher()
            if result == LAUNCHER_CREATED:
                if launcher_on_path():
                    p.detail("Launcher created at ~/.local/bin/recens")
                else:
                    p.detail(
                        "Launcher created at ~/.local/bin/recens; "
                        "add ~/.local/bin to PATH for bare 'recens'"
                    )
            elif result == LAUNCHER_FOREIGN:
                p.detail(
                    "~/.local/bin/recens exists and is not owned by this harness; left unchanged"
                )
            else:
                p.detail("Launcher is already installed")
        else:
            p.detail("Skipped inside the devbox")

        p.begin(7, "Reconciling registered applications")
        app_count = len(manifest.get("apps", {}))
        if app_count == 0:
            p.detail("No applications are registered yet")
        else:
            p.detail(f"Ensuring {app_count} registered application(s) are up to date")
        reconcile_apps(
            paths,
            manifest,
            secrets,
            podman,
            force=bool(
                need_probe
                or cap.get("mode") != previous_mode
                or cap.get("lan_address") != previous_lan
            ),
        )
        save_manifest(paths, manifest)
        apps = manifest.get("apps", {})
        deployed = sum(1 for app in apps.values() if app.get("current_iteration"))
        mode = cap.get("mode")
        done = f"Harness ready on {lan} ({_mode_label(mode)})"
        now = (
            f"PostgreSQL and devbox are running; "
            f"{app_count} app(s) registered, {deployed} deployed"
        )
        if app_count == 0:
            next_option = "recens app add <path>"
        else:
            first = next(iter(apps))
            if providers.present_env():
                next_option = f"recens work {first}"
            else:
                next_option = f"Set a provider key, then recens work {first}"
        p.complete(done, now, next_option)
        if app_count == 0:
            print(f"User guide: {USER_GUIDE_URL}", file=sys.stderr)
        eventlog.emit(
            "action",
            message=done,
            status="ok",
            data={"mode": mode, "apps": app_count, "deployed": deployed, "resumed": had_state},
        )
    return 0

def cmd_status(args: argparse.Namespace) -> int:
    paths = _paths(args)
    manifest = load_manifest(paths)
    podman = None
    try:
        podman = Podman()
    except RecensError:
        pass
    print(_status_text(paths, manifest, podman))
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    paths = _paths(args)
    records = eventlog.read_events(paths, limit=args.limit, app=args.app)
    if args.json:
        for record in records:
            print(json.dumps(record, sort_keys=True))
        return 0
    if not records:
        print("no harness events recorded")
        return 0
    for record in records:
        print(eventlog.format_event(record))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    paths = _paths(args)
    report = run_doctor(paths)
    print(report.render())
    return 1 if report.has_failures() else 0


def cmd_app_add(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, secrets = _load(paths)
        podman = Podman()
        app = add_app(paths, manifest, secrets, podman, args.path)
        log = eventlog.current()
        if log:
            log.set_app(app["slug"])
        message = f"registered {app['slug']} at {app['path']} (host port {app['port']})"
        print(message)
        eventlog.emit("action", message=message)
    return 0


def cmd_app_remove(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, secrets = _load(paths)
        app = state_get_app(manifest, args.slug)
        if args.purge and not args.yes:
            raise RecensError(
                "app purge removes databases, uploads, snapshots, and app credentials; pass --yes to confirm"
            )
        podman = Podman()
        steps = [
            "Stopping app containers and removing its network",
            "Removing app images" + (" and purged data" if args.purge else ""),
        ]
        p = progress.Progress(
            steps,
            past=f"recens app remove {args.slug} started",
        )
        p.begin(0)

        def phase(name: str) -> None:
            if name in ("containers", "network"):
                _advance(p, 0, "Stopping app containers and removing its network")
            elif name in ("data", "images"):
                _advance(
                    p,
                    1,
                    "Removing app images" + (" and purged data" if args.purge else ""),
                )

        remove_app(
            paths,
            manifest,
            secrets,
            podman,
            app["slug"],
            purge=args.purge,
            on_phase=phase,
        )
        message = f"removed {app['slug']}" + (" (purged databases/data)" if args.purge else " (data preserved)")
        p.complete(message, "Application resources removed", "recens app list")
        eventlog.emit("action", message=message, status="ok")
    return 0


def cmd_app_list(args: argparse.Namespace) -> int:
    paths = _paths(args)
    manifest = load_manifest(paths)
    if not manifest.get("apps"):
        print("no applications registered")
        return 0
    for slug, app in manifest["apps"].items():
        print(f"{slug}\tport={app['port']}\tlan={'on' if app.get('lan_enabled') else 'off'}\tcurrent={app.get('current_iteration') or '-'}")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, _secrets = _load(paths)
        podman = Podman()
        p = progress.Progress(
            [
                "Validating project and iteration",
                "Building immutable image (may take several minutes)",
                "Recording iteration",
            ],
            past="recens build started",
        )
        p.begin(0)

        def phase(name: str) -> None:
            if name == "building":
                _advance(p, 1, "Building immutable image (may take several minutes)")
            elif name == "recording":
                _advance(p, 2, "Recording iteration")

        record = build_iteration(paths, manifest, podman, args.slug, on_phase=phase)
        p.complete(
            f"Built {args.slug} iteration {record['id']}",
            f"Image {record['image_id'][:19] if record['image_id'].startswith('sha256:') else record['image_id']} is retained",
            f"recens deploy {args.slug}",
        )
        eventlog.emit(
            "action",
            message=f"built {args.slug} iteration {record['id']}",
            status="ok",
            iteration=record["id"],
            data={"image_id": record["image_id"]},
        )
    return 0


def cmd_deploy(args: argparse.Namespace, fresh_db: bool = False) -> int:
    paths = _paths(args)
    label = "test" if fresh_db else "deploy"
    with locked(paths):
        manifest, secrets = _load(paths)
        podman = Podman()
        p = progress.Progress(
            [
                "Preparing app and database",
                "Applying database changes",
                "Starting testbox and running checks",
                "Recording deployment",
            ],
            past=f"recens {label} started",
        )
        p.begin(0)

        def phase(name: str) -> None:
            mapping = {
                "prepare": (0, "Preparing app and database"),
                "database": (0, "Resetting test database"),
                "migrate": (1, "Applying database migrations"),
                "seed": (1, "Seeding test database"),
                "activate": (2, "Starting testbox and running health/smoke checks"),
                "record": (3, "Recording deployment"),
                "rollback": (3, "Rolling back failed deployment"),
            }
            if name in mapping:
                _advance(p, mapping[name][0], mapping[name][1])

        record = deploy_iteration(
            paths,
            manifest,
            secrets,
            podman,
            args.slug,
            iteration=getattr(args, "iteration", None),
            fresh_db=fresh_db or bool(getattr(args, "fresh_db", False)),
            run_smoke=not bool(getattr(args, "no_smoke", False)),
            on_phase=phase,
        )
        port = (manifest.get("apps", {}).get(args.slug) or {}).get("port")
        p.complete(
            f"{'Tested' if fresh_db else 'Deployed'} {args.slug} iteration {record['id']}",
            f"Testbox is active on port {port}" if port else "Testbox is active",
            "recens status",
        )
        eventlog.emit(
            "action",
            message=f"{label}ed {args.slug} iteration {record['id']}",
            status="ok",
            iteration=record["id"],
            data={"port": port, "fresh_db": fresh_db},
        )
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, secrets = _load(paths)
        podman = Podman()
        p = progress.Progress(
            [
                "Preparing rollback",
                "Restoring test database if needed",
                "Starting target iteration and running checks",
                "Recording rollback",
            ],
            past="recens rollback started",
        )
        p.begin(0)

        def phase(name: str) -> None:
            mapping = {
                "prepare": (0, "Preparing rollback"),
                "database": (1, "Restoring test database"),
                "activate": (2, "Starting target iteration and running checks"),
                "record": (3, "Recording rollback"),
                "rollback": (3, "Recovering previous iteration"),
            }
            if name in mapping:
                _advance(p, mapping[name][0], mapping[name][1])

        record = rollback_iteration(
            paths,
            manifest,
            secrets,
            podman,
            args.slug,
            iteration=args.iteration,
            on_phase=phase,
        )
        p.complete(
            f"Rolled back {args.slug} to iteration {record['id']}",
            "Target testbox is active",
            "recens status",
        )
        eventlog.emit(
            "action",
            message=f"rolled back {args.slug} to iteration {record['id']}",
            status="ok",
            iteration=record["id"],
        )
    return 0


def cmd_db(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, secrets = _load(paths)
        app = state_get_app(manifest, args.slug)
        podman = Podman()
        if args.db_command == "reset":
            if not args.yes:
                raise RecensError("db reset destroys test data; pass --yes to confirm")
            p = progress.Progress(
                [
                    "Preparing app and database",
                    "Resetting and seeding test database",
                    "Restarting testbox",
                ],
                past="recens db reset started",
            )
            p.begin(0)
            stop_active(manifest, podman, app)
            p.begin(1)
            reset_test_db(paths, manifest, secrets, podman, app)
            p.begin(2)
            reconcile_apps(paths, manifest, secrets, podman)
            save_manifest(paths, manifest)
            p.complete(
                f"Reset test database for {args.slug}",
                "Testbox restarted",
                "recens status",
            )
            eventlog.emit("action", message=f"reset test database for {args.slug}", status="ok")
        elif args.db_command == "snapshot":
            p = progress.Progress(["Preparing app", "Writing test database snapshot"], past="recens db snapshot started")
            p.begin(0)
            prepare_app(paths, manifest, secrets, podman, app)
            if args.file:
                target = Path(args.file).expanduser()
            else:
                target = paths.snapshots_dir / f"{args.slug}-manual-{int(time.time())}.dump"
            p.begin(1)
            snapshot_test_database(manifest, app, podman, target)
            p.complete(f"Snapshot written: {target}", "Test database snapshot is ready", f"recens db restore {args.slug} {target} --yes")
            eventlog.emit("action", message=f"snapshot written: {target}", status="ok")
        elif args.db_command == "restore":
            if not args.yes:
                raise RecensError("db restore overwrites the test database; pass --yes to confirm")
            p = progress.Progress(
                [
                    "Preparing app",
                    "Restoring test database",
                    "Restarting testbox",
                ],
                past="recens db restore started",
            )
            p.begin(0)
            prepare_app(paths, manifest, secrets, podman, app)
            stop_active(manifest, podman, app)
            p.begin(1)
            restore_test_database(manifest, app, podman, Path(args.file).expanduser())
            p.begin(2)
            reconcile_apps(paths, manifest, secrets, podman)
            save_manifest(paths, manifest)
            p.complete(
                f"Test database restored for {args.slug}",
                "Testbox restarted",
                "recens status",
            )
            eventlog.emit("action", message=f"test database restored for {args.slug}", status="ok")
    return 0

def cmd_logs(args: argparse.Namespace) -> int:
    paths = _paths(args)
    manifest = load_manifest(paths)
    app = state_get_app(manifest, args.slug)
    key = "ingress" if args.ingress else "testbox"
    item = app.get("resources", {}).get(key)
    if not item:
        raise RecensError(f"no {key} container recorded for {args.slug}")
    podman = Podman()
    eventlog.emit("action", message=f"showing {key} logs for {args.slug}", data={"follow": not args.no_follow})
    return podman.logs(item["id"], follow=not args.no_follow)


def cmd_prune(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, _secrets = _load(paths)
        podman = Podman()
        if not args.yes:
            candidates = prune_images(paths, manifest, podman, dry_run=True)
            if not candidates:
                print("nothing to prune")
                eventlog.emit("action", message="prune preview: nothing to prune")
            else:
                for item in candidates:
                    print(f"would remove {item['slug']} {item['iteration']} {item['image_id']}")
                print("pass --yes to prune")
                eventlog.emit("action", message=f"prune preview: {len(candidates)} candidate(s)", data={"candidates": len(candidates)})
            return 0
        removed = prune_images(paths, manifest, podman)
        for item in removed:
            print(f"pruned {item['slug']} {item['iteration']} {item['image_id']}")
        if not removed:
            print("nothing to prune")
        eventlog.emit("action", message=f"pruned {len(removed)} image(s)", status="ok", data={"removed": len(removed)})
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    paths = _paths(args)
    if paths.in_devbox:
        raise RecensError("run 'recens remove' on the host, not from inside the devbox")
    purge = bool(args.purge)
    with locked(paths):
        manifest, secrets = _load(paths)
        if purge and not args.yes:
            raise RecensError("remove --purge deletes volumes, images, and state; pass --yes to confirm")
        podman = Podman()
        steps = [
            "Stopping application containers and networks",
            "Stopping PostgreSQL and devbox",
            "Removing core networks",
            "Removing images and purged state" if purge else "Saving preserved state",
        ]
        p = progress.Progress(steps, past="recens remove started")
        p.begin(0)
        for slug, app in list(manifest.get("apps", {}).items()):
            stop_active(manifest, podman, app)
            net = app.get("resources", {}).get("network")
            if net:
                pg_id = manifest.get("core", {}).get("containers", {}).get("postgres", {}).get("id")
                if pg_id:
                    podman.network_disconnect(net.get("name", net.get("id", "")), pg_id)
                if podman.exists("network", net.get("id", "")):
                    podman.network_rm(net["id"])
                app["resources"].pop("network", None)
            if purge:
                uploads = app.get("resources", {}).get("uploads")
                if uploads and podman.exists("volume", uploads.get("id", "")):
                    podman.volume_rm(uploads["id"])
                for record in app.get("iterations", {}).values():
                    image_id = record.get("image_id")
                    if image_id:
                        img_labels = podman.image_labels(image_id)
                        if (
                            img_labels.get("io.recens-dev.installation") == manifest.get("installation_id")
                            and img_labels.get("io.recens-dev.app") == slug
                        ):
                            podman.run(["image", "rm", image_id], check=False)

        p.begin(1)
        core = manifest.setdefault("core", {})
        for key in ("devbox", "postgres"):
            item = core.get("containers", {}).pop(key, None)
            if item and podman.exists("container", item.get("id", "")):
                podman.rm_container(item["id"])

        p.begin(2)
        for key in ("edge", "devbox"):
            item = core.get("networks", {}).pop(key, None)
            if item and podman.exists("network", item.get("id", "")):
                podman.network_rm(item["id"])

        p.begin(3)
        if purge:
            for key in list(core.get("volumes", {}).keys()):
                item = core["volumes"].pop(key)
                if podman.exists("volume", item.get("id", "")):
                    podman.volume_rm(item["id"])
            image = core.get("images", {}).pop("devbox", None)
            if image:
                image_id = image.get("id")
                if image_id and podman.image_id(image_id):
                    img_labels = podman.image_labels(image_id)
                    if img_labels.get("io.recens-dev.installation") == manifest.get("installation_id"):
                        podman.run(["image", "rm", image_id], check=False)
            eventlog.emit("action", message="removed harness resources and purged data", status="ok")
            p.complete(
                "Removed harness resources and purged data",
                "State, event logs, volumes, and harness images are gone",
                "recens up",
            )
            eventlog.disable()
            for directory in (paths.snapshots_dir, paths.generated_dir, paths.logs_dir):
                if directory.exists():
                    shutil.rmtree(str(directory), ignore_errors=True)
            try:
                paths.manifest_file.unlink()
            except FileNotFoundError:
                pass
            try:
                paths.secrets_file.unlink()
            except FileNotFoundError:
                pass
        else:
            save_manifest(paths, manifest)
            message = "removed harness containers/networks; data volumes and images preserved"
            p.complete(message, "Containers and networks are gone; state and data were preserved", "recens up")
            eventlog.emit("action", message=message, status="ok")
    if purge:
        try:
            paths.lock_file.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        try:
            paths.state_dir.rmdir()
        except OSError:
            pass
    return 0

def cmd_work(args: argparse.Namespace) -> int:
    paths = _paths(args)
    manifest, secrets = _load(paths)
    podman = Podman()
    return work(paths, manifest, secrets, podman, args.slug, model=getattr(args, "model", None))


def cmd_open(args: argparse.Namespace) -> int:
    paths = _paths(args)
    manifest = load_manifest(paths)
    podman = Podman()
    return open_session(paths, manifest, podman, args.path, model=getattr(args, "model", None))


def cmd_version(args: argparse.Namespace) -> int:
    print(f"recens-dev {__version__}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="recens", description="recens-dev local development harness")
    parser.add_argument("--version", action="version", version=f"recens-dev {__version__}")
    _add_common(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("up", help="ensure core services and registered applications are running")
    _add_common(p, suppress=True)
    p.add_argument("--reprobe", action="store_true", help="re-run the network capability probe")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("status", help="show applications and current LAN URLs")
    _add_common(p, suppress=True)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("history", help="show recent harness event log entries")
    _add_common(p, suppress=True)
    p.add_argument("--limit", type=int, default=50, help="number of recent entries to show")
    p.add_argument("--app", help="filter entries for an application slug")
    p.add_argument("--json", action="store_true", help="emit raw JSON records")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("doctor", help="read-only checks for prerequisites and state")
    _add_common(p, suppress=True)
    p.set_defaults(func=cmd_doctor)

    app = sub.add_parser("app", help="register or remove applications")
    _add_common(app, suppress=True)
    app_sub = app.add_subparsers(dest="app_command", required=True)
    p = app_sub.add_parser("add", help="register a project directory")
    _add_common(p, suppress=True)
    p.add_argument("path")
    p.set_defaults(func=cmd_app_add)
    p = app_sub.add_parser("remove", help="remove an application")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("--purge", action="store_true", help="also drop its databases and data")
    p.set_defaults(func=cmd_app_remove)
    p = app_sub.add_parser("list", help="list registered applications")
    _add_common(p, suppress=True)
    p.set_defaults(func=cmd_app_list)

    p = sub.add_parser("build", help="build an immutable runtime iteration")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("deploy", help="deploy an iteration and replace the active testbox")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("--iteration")
    p.add_argument("--fresh-db", action="store_true", help="reset the test database and seed it")
    p.add_argument("--no-smoke", action="store_true", help="skip the configured smoke command")
    p.set_defaults(func=cmd_deploy)

    p = sub.add_parser("test", help="deploy with a fresh test database and smoke checks")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("--iteration")
    p.add_argument("--no-smoke", action="store_true", help="skip the configured smoke command")
    p.set_defaults(func=lambda a: cmd_deploy(a, fresh_db=True))

    p = sub.add_parser("rollback", help="restore a retained iteration")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("--iteration")
    p.set_defaults(func=cmd_rollback)

    db = sub.add_parser("db", help="explicit test-database operations")
    _add_common(db, suppress=True)
    db_sub = db.add_subparsers(dest="db_command", required=True)
    p = db_sub.add_parser("reset", help="reset the test database from migrations and seed")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.set_defaults(func=cmd_db)
    p = db_sub.add_parser("snapshot", help="write a test-database snapshot")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("file", nargs="?")
    p.set_defaults(func=cmd_db)
    p = db_sub.add_parser("restore", help="restore the test database from a snapshot")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("file")
    p.set_defaults(func=cmd_db)

    p = sub.add_parser("logs", help="follow an application testbox log")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("--no-follow", action="store_true")
    p.add_argument("--ingress", action="store_true")
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("prune", help="remove old harness-owned iteration images")
    _add_common(p, suppress=True)
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("remove", help="stop and remove harness resources")
    _add_common(p, suppress=True)
    p.add_argument("--purge", action="store_true", help="also remove volumes, images, and state")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("open", help="open opencode in the devbox without an application")
    _add_common(p, suppress=True)
    p.add_argument("path", nargs="?", help="optional directory inside the projects root")
    p.add_argument("--model", help="opencode model as provider/model")
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("work", help="open opencode in an application with its development database")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.add_argument("--model", help="opencode model as provider/model")
    p.set_defaults(func=cmd_work)

    p = sub.add_parser("version", help="show the harness version")
    _add_common(p, suppress=True)
    p.set_defaults(func=cmd_version)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        paths = _paths(args)
    except RecensError as exc:
        print(f"recens: {redaction.redact_text(str(exc))}", file=sys.stderr)
        return 1
    log = eventlog.configure(
        paths,
        _command_name(args),
        raw_argv,
        app=getattr(args, "slug", None),
    )
    try:
        rc = int(args.func(args) or 0)
        log.finish("ok", rc)
        progress.clear()
        return rc
    except RecensError as exc:
        detail = redaction.redact_text(str(exc))
        p = progress.current()
        if p is not None and not p.finished:
            p.fail(_recovery_hint(args))
        eventlog.emit("error", level="error", status="failed", message=detail)
        print(f"recens: {detail}", file=sys.stderr)
        log.finish("error", 1, detail)
        progress.clear()
        return 1
    except KeyboardInterrupt:
        p = progress.current()
        if p is not None and not p.finished:
            p.fail("Rerun the command when ready")
        eventlog.emit("error", level="error", status="interrupted", message="interrupted")
        print("recens: interrupted", file=sys.stderr)
        log.finish("interrupted", 130, "interrupted")
        progress.clear()
        return 130
