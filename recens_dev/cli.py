from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, images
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
from .devbox import ensure_devbox, ensure_devbox_image, work
from .doctor import run_doctor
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
        config = ensure_config(paths)
        paths.ensure_state_dirs()
        manifest = init_state(paths)
        secrets = load_secrets(paths)
        podman = Podman()
        if not podman.rootless():
            raise RecensError("Podman is not rootless; refusing to run the harness")
        lan = detect_lan_address(paths, getattr(args, "lan_address", None) or config.get("lan_address"))
        paths.lan_address = lan
        if config.get("lan_address") != lan:
            config["lan_address"] = lan
            save_config(paths, config)
        for ref in images.REQUIRED_IMAGES:
            podman.ensure_image(ref)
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
        if need_probe:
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
            print(f"network capability: {mode} ({detail})")
        else:
            print(f"network capability: {cap.get('mode')}")
        devbox_net, _edge = ensure_core_networks(podman, manifest)
        from .database import ensure_postgres

        ensure_postgres(paths, manifest, secrets, podman, devbox_net)
        if not paths.in_devbox:
            ensure_devbox(paths, manifest, podman)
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
        print(_status_text(paths, manifest, podman))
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
        print(f"registered {app['slug']} at {app['path']} (host port {app['port']})")
    return 0


def cmd_app_remove(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, secrets = _load(paths)
        app = state_get_app(manifest, args.slug)
        if args.purge and not args.yes:
            raise RecensError("app purge removes test/development databases; pass --yes to confirm")
        podman = Podman()
        remove_app(paths, manifest, secrets, podman, app["slug"], purge=args.purge)
        print(f"removed {app['slug']}" + (" (purged databases/data)" if args.purge else " (data preserved)"))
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
        record = build_iteration(paths, manifest, podman, args.slug)
        print(f"built {args.slug} iteration {record['id']} image={record['image_id']}")
    return 0


def cmd_deploy(args: argparse.Namespace, fresh_db: bool = False) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, secrets = _load(paths)
        podman = Podman()
        record = deploy_iteration(
            paths,
            manifest,
            secrets,
            podman,
            args.slug,
            iteration=getattr(args, "iteration", None),
            fresh_db=fresh_db or bool(getattr(args, "fresh_db", False)),
            run_smoke=not bool(getattr(args, "no_smoke", False)),
        )
        print(f"deployed {args.slug} iteration {record['id']}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    paths = _paths(args)
    with locked(paths):
        manifest, secrets = _load(paths)
        podman = Podman()
        record = rollback_iteration(
            paths,
            manifest,
            secrets,
            podman,
            args.slug,
            iteration=args.iteration,
        )
        print(f"rolled back {args.slug} to iteration {record['id']}")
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
            stop_active(manifest, podman, app)
            reset_test_db(paths, manifest, secrets, podman, app)
            reconcile_apps(paths, manifest, secrets, podman)
            save_manifest(paths, manifest)
            print(f"reset test database for {args.slug}")
        elif args.db_command == "snapshot":
            prepare_app(paths, manifest, secrets, podman, app)
            if args.file:
                target = Path(args.file).expanduser()
            else:
                target = paths.snapshots_dir / f"{args.slug}-manual-{int(time.time())}.dump"
            snapshot_test_database(manifest, app, podman, target)
            print(f"snapshot written: {target}")
        elif args.db_command == "restore":
            if not args.yes:
                raise RecensError("db restore overwrites the test database; pass --yes to confirm")
            prepare_app(paths, manifest, secrets, podman, app)
            stop_active(manifest, podman, app)
            restore_test_database(manifest, app, podman, Path(args.file).expanduser())
            reconcile_apps(paths, manifest, secrets, podman)
            save_manifest(paths, manifest)
            print(f"test database restored for {args.slug}")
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
            else:
                for item in candidates:
                    print(f"would remove {item['slug']} {item['iteration']} {item['image_id']}")
                print("pass --yes to prune")
            return 0
        removed = prune_images(paths, manifest, podman)
        for item in removed:
            print(f"pruned {item['slug']} {item['iteration']} {item['image_id']}")
        if not removed:
            print("nothing to prune")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    paths = _paths(args)
    if paths.in_devbox:
        raise RecensError("run 'recens remove' on the host, not from inside the devbox")
    with locked(paths):
        manifest, secrets = _load(paths)
        if args.purge and not args.yes:
            raise RecensError("remove --purge deletes volumes, images, and state; pass --yes to confirm")
        podman = Podman()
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
            if args.purge:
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
        core = manifest.setdefault("core", {})
        for key in ("devbox", "postgres"):
            item = core.get("containers", {}).pop(key, None)
            if item and podman.exists("container", item.get("id", "")):
                podman.rm_container(item["id"])
        for key in ("edge", "devbox"):
            item = core.get("networks", {}).pop(key, None)
            if item and podman.exists("network", item.get("id", "")):
                podman.network_rm(item["id"])
        if args.purge:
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
            for path in list(paths.snapshots_dir.glob("*")) if paths.snapshots_dir.exists() else []:
                try:
                    path.unlink()
                except OSError:
                    pass
            for path in list(paths.generated_dir.glob("*")) if paths.generated_dir.exists() else []:
                try:
                    path.unlink()
                except OSError:
                    pass
            try:
                paths.manifest_file.unlink()
            except FileNotFoundError:
                pass
            try:
                paths.secrets_file.unlink()
            except FileNotFoundError:
                pass
            print("removed harness resources and purged data")
        else:
            save_manifest(paths, manifest)
            print("removed harness containers/networks; data volumes and images preserved")
    return 0


def cmd_work(args: argparse.Namespace) -> int:
    paths = _paths(args)
    manifest, secrets = _load(paths)
    podman = Podman()
    return work(paths, manifest, secrets, podman, args.slug)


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

    p = sub.add_parser("work", help="open opencode in an application with its development database")
    _add_common(p, suppress=True)
    p.add_argument("slug")
    p.set_defaults(func=cmd_work)

    p = sub.add_parser("version", help="show the harness version")
    _add_common(p, suppress=True)
    p.set_defaults(func=cmd_version)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except RecensError as exc:
        print(f"recens: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("recens: interrupted", file=sys.stderr)
        return 130
