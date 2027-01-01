from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import ingress, leakguard, network
from .apps import (
    descriptor_for_iteration,
    ingress_name,
    testbox_name,
    uploads_volume_name,
)
from .build import latest_iteration
from .config import Paths
from .database import (
    ensure_app_databases,
    ensure_network_attachment,
    pg_ip,
    reset_test_database,
    restore_test_database,
    snapshot_test_database,
    test_db_url,
)
from .ingress import create_ingress, remove_ingress, wait_http
from .network import (
    ensure_app_network,
    ensure_core_networks,
    ensure_volume,
    host_http_ok,
)
from .podman import Podman
from .state import (
    get_app,
    labels,
    resource_name,
    save_manifest,
)
from .util import RecensError


def _mode(manifest: Dict[str, Any]) -> str:
    mode = (manifest.get("capability") or {}).get("mode")
    if mode not in ("direct", "ingress"):
        raise RecensError("network capability is not recorded; run 'recens up' first")
    return mode


def _lan_address(paths: Paths, app: Dict[str, Any]) -> Optional[str]:
    if not app.get("lan_enabled"):
        return None
    if not paths.lan_address:
        raise RecensError("application has LAN exposure enabled but no LAN address is configured")
    return paths.lan_address


def _image_for(app: Dict[str, Any], iteration_id: str) -> Dict[str, Any]:
    record = app.get("iterations", {}).get(iteration_id)
    if not record:
        raise RecensError(f"unknown iteration {iteration_id}")
    return record


def _remove_named_if_owned(
    manifest: Dict[str, Any], podman: Podman, name: str
) -> None:
    if not podman.exists("container", name):
        return
    item = podman.inspect("container", name) or {}
    item_labels = (item.get("Config") or {}).get("Labels") or {}
    if item_labels.get("io.recens-dev.installation") != manifest.get("installation_id"):
        raise RecensError(f"container {name} exists but is not owned by this installation")
    podman.rm_container(name)


def stop_active(
    manifest: Dict[str, Any], podman: Podman, app: Dict[str, Any]
) -> None:
    resources = app.setdefault("resources", {})
    for key in ("ingress", "testbox"):
        item = resources.get(key)
        if item and item.get("id"):
            if podman.exists("container", item["id"]):
                podman.rm_container(item["id"])
            resources.pop(key, None)
    _remove_named_if_owned(manifest, podman, ingress_name(manifest, app))
    _remove_named_if_owned(manifest, podman, testbox_name(manifest, app))


def prepare_app(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
) -> Tuple[str, str, str, str]:
    devbox_net, edge_net = ensure_core_networks(podman, manifest)
    app_net_id = ensure_app_network(podman, manifest, app)
    app_net_name = app["resources"]["network"]["name"]
    pg_id = manifest.get("core", {}).get("containers", {}).get("postgres", {}).get("id")
    if not pg_id or not podman.exists("container", pg_id):
        raise RecensError("PostgreSQL is not running; run 'recens up' first")
    ensure_network_attachment(manifest, podman, pg_id, app_net_name)
    ensure_app_databases(paths, manifest, secrets, app, podman)
    pg_host = pg_ip(podman, manifest, app_net_name)
    edge_name = (manifest.get("core", {}).get("networks", {}).get("edge") or {}).get("name") or resource_name(manifest, "edge-net")
    return app_net_id, app_net_name, edge_name, pg_host


def _base_env(
    app: Dict[str, Any], descriptor: Dict[str, Any], secrets: Dict[str, Any], pg_host: str
) -> Dict[str, str]:
    env = dict(descriptor["runtime"].get("env") or {})
    env["PORT"] = str(descriptor["runtime"]["port"])
    env["DATABASE_URL"] = test_db_url(app, secrets, pg_host)
    return env


def _run_image_command(
    podman: Podman,
    image_id: str,
    network_name: str,
    env: Dict[str, str],
    user: str,
    command: List[str],
    label: str,
) -> None:
    proc = podman.run_oneshot(
        image_id,
        network=network_name,
        env=env,
        user=user,
        entrypoint=command[0],
        argv=command[1:],
        extra=[
            "--read-only",
            "--tmpfs",
            "/tmp:rw,size=64m",
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges",
        ],
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise RecensError(f"{label} failed: {detail}")


def _start_testbox(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
    iteration_id: str,
    *,
    app_network: str,
    pg_host: str,
    mode: str,
    lan_address: Optional[str],
) -> Tuple[str, str]:
    record = _image_for(app, iteration_id)
    image_id = record.get("image_id")
    if not image_id or not podman.image_id(image_id):
        raise RecensError(f"image for iteration {iteration_id} is missing")
    descriptor = record["descriptor"]
    leaks = leakguard.descriptor_secret_paths(descriptor, leakguard.present_values())
    if leaks:
        raise RecensError(
            "refusing to start testbox: descriptor contains secret material: " + ", ".join(leaks)
        )
    runtime = descriptor["runtime"]
    name = testbox_name(manifest, app)
    _remove_named_if_owned(manifest, podman, name)
    env = _base_env(app, descriptor, secrets, pg_host)
    args = [
        "run",
        "-d",
        "--name",
        name,
        "--network",
        app_network,
        "--pull=never",
        "--restart=no",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=64m",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        str(runtime["user"]),
        "--memory",
        str(runtime["memory"]),
        "--cpus",
        str(runtime["cpus"]),
    ]
    for key, value in env.items():
        args.extend(["--env", f"{key}={value}"])
    if runtime.get("uploads"):
        uploads = ensure_volume(
            podman,
            manifest,
            key="uploads",
            name=uploads_volume_name(manifest, app),
            app=app,
            label_kind="uploads",
        )
        args.extend(["--volume", f"{uploads}:/data/uploads:U"])
    if mode == "direct":
        port = int(app["port"])
        inner = int(runtime["port"])
        args.extend(["-p", f"127.0.0.1:{port}:{inner}"])
        if app.get("lan_enabled") and lan_address:
            args.extend(["-p", f"{lan_address}:{port}:{inner}"])
    for key, value in labels(manifest, "testbox", slug=app["slug"], iteration=iteration_id).items():
        args.extend(["--label", f"{key}={value}"])
    args.append(image_id)
    podman.run(args, timeout=120)
    item = podman.inspect("container", name) or {}
    container_id = str(item.get("Id") or name)
    app.setdefault("resources", {})["testbox"] = {"id": container_id, "name": name}
    ip = podman.container_ip(container_id, app_network)
    if not ip:
        raise RecensError("testbox has no IP address on the application network")
    return container_id, ip


def _start_ingress(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
    iteration_id: str,
    *,
    testbox_id: str,
    testbox_ip: str,
    app_network: str,
    edge_network: str,
    lan_address: Optional[str],
) -> Tuple[str, str]:
    record = _image_for(app, iteration_id)
    runtime = record["descriptor"]["runtime"]
    ingress_id = create_ingress(
        paths,
        manifest,
        podman,
        app,
        testbox_id,
        testbox_ip,
        app_network,
        edge_network,
        lan_address,
        int(runtime["port"]),
    )
    name = ingress_name(manifest, app)
    app.setdefault("resources", {})["ingress"] = {"id": ingress_id, "name": name}
    ip = podman.container_ip(ingress_id, edge_network)
    if not ip:
        raise RecensError("ingress has no IP address on the edge network")
    return ingress_id, ip


def _health(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
    iteration_id: str,
    *,
    app_network: str,
    edge_network: str,
    mode: str,
    testbox_id: str,
    testbox_ip: str,
    ingress_id: Optional[str],
    ingress_ip: Optional[str],
    lan_address: Optional[str],
    timeout: float = 45.0,
    run_smoke: bool = True,
) -> None:
    record = _image_for(app, iteration_id)
    runtime = record["descriptor"]["runtime"]
    health = runtime["health"]
    inner = int(runtime["port"])
    ok, detail = wait_http(
        podman,
        app_network,
        f"http://{testbox_ip}:{inner}{health}",
        timeout=timeout,
    )
    if not ok:
        raise RecensError(f"health check failed on application network: {detail}")
    if mode == "ingress" and ingress_ip:
        ok, detail = wait_http(
            podman,
            edge_network,
            f"http://{ingress_ip}:8080{health}",
            timeout=15,
        )
        if not ok:
            raise RecensError(f"health check failed through ingress: {detail}")
    port = int(app["port"])
    ok, detail = host_http_ok(podman, f"http://127.0.0.1:{port}{health}", timeout=4)
    if not ok:
        raise RecensError(f"health check failed on host loopback: {detail}")
    smoke = record["descriptor"].get("database", {}).get("smoke")
    if run_smoke and smoke:
        proc = podman.exec_capture(testbox_id, smoke, check=False)
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip()
            raise RecensError(f"smoke check failed: {detail}")


def _activate(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
    iteration_id: str,
    *,
    app_network: str,
    edge_network: str,
    pg_host: str,
    mode: str,
    lan_address: Optional[str],
    run_smoke: bool = True,
) -> None:
    testbox_id, testbox_ip = _start_testbox(
        paths,
        manifest,
        secrets,
        podman,
        app,
        iteration_id,
        app_network=app_network,
        pg_host=pg_host,
        mode=mode,
        lan_address=lan_address,
    )
    ingress_id = None
    ingress_ip = None
    if mode == "ingress":
        ingress_id, ingress_ip = _start_ingress(
            paths,
            manifest,
            podman,
            app,
            iteration_id,
            testbox_id=testbox_id,
            testbox_ip=testbox_ip,
            app_network=app_network,
            edge_network=edge_network,
            lan_address=lan_address,
        )
    _health(
        paths,
        manifest,
        secrets,
        podman,
        app,
        iteration_id,
        app_network=app_network,
        edge_network=edge_network,
        mode=mode,
        testbox_id=testbox_id,
        testbox_ip=testbox_ip,
        ingress_id=ingress_id,
        ingress_ip=ingress_ip,
        lan_address=lan_address,
        run_smoke=run_smoke,
    )


def _snapshot_path(paths: Paths, slug: str, name: str) -> Path:
    return paths.snapshots_dir / f"{slug}-{name}.dump"


def _safety_snapshot(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
    name: str,
) -> Optional[Path]:
    if not app.get("current_iteration"):
        return None
    path = _snapshot_path(paths, app["slug"], name)
    snapshot_test_database(manifest, app, podman, path)
    return path


def _recover_pending(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
) -> None:
    pending = app.get("pending")
    if not pending:
        return
    mode = _mode(manifest)
    lan = _lan_address(paths, app)
    _, app_network, edge_network, pg_host = prepare_app(paths, manifest, secrets, podman, app)
    stop_active(manifest, podman, app)
    safety = pending.get("safety_snapshot")
    if safety and Path(safety).exists():
        restore_test_database(manifest, app, podman, Path(safety))
    from_id = pending.get("from_iteration")
    if from_id:
        _activate(
            paths,
            manifest,
            secrets,
            podman,
            app,
            from_id,
            app_network=app_network,
            edge_network=edge_network,
            pg_host=pg_host,
            mode=mode,
            lan_address=lan,
        )
    app["pending"] = None
    save_manifest(paths, manifest)


def _rollback_failed(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
) -> None:
    _recover_pending(paths, manifest, secrets, podman, app)


def _prune_snapshots(paths: Paths, slug: str) -> None:
    files = sorted(paths.snapshots_dir.glob(f"{slug}-*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[6:]:
        try:
            old.unlink()
        except OSError:
            pass


def deploy_iteration(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    slug: str,
    *,
    iteration: Optional[str] = None,
    fresh_db: bool = False,
    run_smoke: bool = True,
    on_phase: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    def phase(name: str) -> None:
        if on_phase:
            on_phase(name)

    app = get_app(manifest, slug)
    if app.get("pending"):
        _recover_pending(paths, manifest, secrets, podman, app)
    mode = _mode(manifest)
    lan = _lan_address(paths, app)
    if iteration is None:
        record = latest_iteration(app)
        if not record:
            raise RecensError(f"no built iterations for {slug}; run 'recens build {slug}' first")
        iteration = record["id"]
    target = _image_for(app, iteration)
    if not target.get("image_id") or not podman.image_id(target["image_id"]):
        raise RecensError(f"image for iteration {iteration} is missing")
    old_current = app.get("current_iteration")
    phase("prepare")
    _, app_network, edge_network, pg_host = prepare_app(paths, manifest, secrets, podman, app)
    safety = _safety_snapshot(paths, manifest, podman, app, f"pre-{iteration}")
    app["pending"] = {
        "kind": "deploy",
        "from_iteration": old_current,
        "to_iteration": iteration,
        "safety_snapshot": str(safety) if safety else None,
        "started_at": time.time(),
    }
    save_manifest(paths, manifest)
    try:
        stop_active(manifest, podman, app)
        if fresh_db:
            phase("database")
            reset_test_database(manifest, app, podman)
        env = _base_env(app, target["descriptor"], secrets, pg_host)
        db = target["descriptor"].get("database") or {}
        if db.get("migrate"):
            phase("migrate")
            _run_image_command(
                podman,
                target["image_id"],
                app_network,
                env,
                str(target["descriptor"]["runtime"]["user"]),
                list(db["migrate"]),
                "migration",
            )
        if fresh_db and db.get("seed"):
            phase("seed")
            _run_image_command(
                podman,
                target["image_id"],
                app_network,
                env,
                str(target["descriptor"]["runtime"]["user"]),
                list(db["seed"]),
                "seed",
            )
        phase("activate")
        _activate(
            paths,
            manifest,
            secrets,
            podman,
            app,
            iteration,
            app_network=app_network,
            edge_network=edge_network,
            pg_host=pg_host,
            mode=mode,
            lan_address=lan,
            run_smoke=run_smoke,
        )
        phase("record")
        record = _image_for(app, iteration)
        record["status"] = "deployed"
        record["deployed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if old_current != iteration:
            app["previous_iteration"] = old_current
        app["current_iteration"] = iteration
        app["pending"] = None
        save_manifest(paths, manifest)
        _prune_snapshots(paths, slug)
        return record
    except Exception as exc:  # noqa: BLE001
        phase("rollback")
        save_manifest(paths, manifest)
        try:
            _rollback_failed(paths, manifest, secrets, podman, app)
        except Exception as rb_exc:  # noqa: BLE001
            raise RecensError(f"deploy failed: {exc}; rollback failed: {rb_exc}") from rb_exc
        raise RecensError(f"deploy failed and was rolled back: {exc}") from exc


def rollback_iteration(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    slug: str,
    *,
    iteration: Optional[str] = None,
    on_phase: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    def phase(name: str) -> None:
        if on_phase:
            on_phase(name)

    app = get_app(manifest, slug)
    if app.get("pending"):
        _recover_pending(paths, manifest, secrets, podman, app)
    mode = _mode(manifest)
    lan = _lan_address(paths, app)
    current = app.get("current_iteration")
    if not current:
        raise RecensError(f"no current iteration for {slug}")
    target_id = iteration or app.get("previous_iteration")
    if not target_id:
        raise RecensError(f"no previous iteration to roll back to for {slug}")
    if target_id == current:
        raise RecensError("target iteration is already current")
    target = _image_for(app, target_id)
    if not target.get("image_id") or not podman.image_id(target["image_id"]):
        raise RecensError(f"image for iteration {target_id} is missing")
    phase("prepare")
    _, app_network, edge_network, pg_host = prepare_app(paths, manifest, secrets, podman, app)
    safety = _safety_snapshot(paths, manifest, podman, app, f"pre-rollback-{target_id}")
    current_schema = (_image_for(app, current)["descriptor"].get("database") or {}).get("schema_revision")
    target_schema = (target["descriptor"].get("database") or {}).get("schema_revision")
    restore_path: Optional[Path] = None
    if current_schema != target_schema:
        candidate = _snapshot_path(paths, slug, f"pre-{current}")
        if not candidate.exists():
            raise RecensError(
                f"schema changed and no compatible pre-{current} snapshot exists; refusing rollback"
            )
        restore_path = candidate
    app["pending"] = {
        "kind": "rollback",
        "from_iteration": current,
        "to_iteration": target_id,
        "safety_snapshot": str(safety) if safety else None,
        "restore_snapshot": str(restore_path) if restore_path else None,
        "started_at": time.time(),
    }
    save_manifest(paths, manifest)
    try:
        stop_active(manifest, podman, app)
        if restore_path:
            phase("database")
            restore_test_database(manifest, app, podman, restore_path)
        phase("activate")
        _activate(
            paths,
            manifest,
            secrets,
            podman,
            app,
            target_id,
            app_network=app_network,
            edge_network=edge_network,
            pg_host=pg_host,
            mode=mode,
            lan_address=lan,
        )
        phase("record")
        app["previous_iteration"] = current
        app["current_iteration"] = target_id
        app["pending"] = None
        target["status"] = "deployed"
        save_manifest(paths, manifest)
        _prune_snapshots(paths, slug)
        return target
    except Exception as exc:  # noqa: BLE001
        phase("rollback")
        save_manifest(paths, manifest)
        try:
            _rollback_failed(paths, manifest, secrets, podman, app)
        except Exception as rb_exc:  # noqa: BLE001
            raise RecensError(f"rollback failed: {exc}; recovery failed: {rb_exc}") from rb_exc
        raise RecensError(f"rollback failed and was reverted: {exc}") from exc


def reconcile_apps(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    *,
    force: bool = False,
) -> None:
    for slug, app in list(manifest.get("apps", {}).items()):
        if app.get("pending"):
            _recover_pending(paths, manifest, secrets, podman, app)
            continue
        current = app.get("current_iteration")
        if not current:
            continue
        mode = _mode(manifest)
        lan = _lan_address(paths, app)
        _, app_network, edge_network, pg_host = prepare_app(paths, manifest, secrets, podman, app)
        item = app.get("resources", {}).get("testbox")
        running = False
        if item and podman.exists("container", item.get("id", "")):
            running = podman.container_running(item["id"])
        if running and mode == "direct" and not force:
            continue
        if running and mode == "ingress" and not force:
            ing = app.get("resources", {}).get("ingress")
            if ing and podman.exists("container", ing.get("id", "")) and podman.container_running(ing["id"]):
                continue
        stop_active(manifest, podman, app)
        _activate(
            paths,
            manifest,
            secrets,
            podman,
            app,
            current,
            app_network=app_network,
            edge_network=edge_network,
            pg_host=pg_host,
            mode=mode,
            lan_address=lan,
        )
        save_manifest(paths, manifest)


def reset_test_db(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
) -> None:
    _, app_network, _, pg_host = prepare_app(paths, manifest, secrets, podman, app)
    reset_test_database(manifest, app, podman)
    iteration = app.get("current_iteration")
    record = app.get("iterations", {}).get(iteration) if iteration else None
    if not record:
        record = latest_iteration(app)
    if not record:
        return
    descriptor = record["descriptor"]
    env = _base_env(app, descriptor, secrets, pg_host)
    db = descriptor.get("database") or {}
    user = str(descriptor["runtime"]["user"])
    image_id = record.get("image_id")
    if not image_id:
        return
    if db.get("migrate"):
        _run_image_command(podman, image_id, app_network, env, user, list(db["migrate"]), "migration")
    if db.get("seed"):
        _run_image_command(podman, image_id, app_network, env, user, list(db["seed"]), "seed")
