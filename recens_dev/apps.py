from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import leakguard
from .config import Paths
from .database import db_names, drop_app_databases
from .network import pick_port
from .podman import Podman
from .state import (
    ensure_app_secrets,
    get_app,
    labels,
    resource_name,
    save_manifest,
    save_secrets,
)
from .util import RecensError, read_json


DESCRIPTOR_NAME = "recens.json"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
USER_RE = re.compile(r"^[^:\s]+(:[^:\s]+)?$")


def _rel_under(path: Path, root: Path, what: str) -> Path:
    try:
        resolved = path.resolve()
        resolved.relative_to(root.resolve())
        return resolved
    except ValueError as exc:
        raise RecensError(f"{what} must be inside the project directory: {path}") from exc


def _command(value: Any, field: str) -> Optional[List[str]]:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x for x in value):
        raise RecensError(f"{field} must be a non-empty list of strings")
    return list(value)


def validate_descriptor(data: Dict[str, Any], project_dir: Path) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise RecensError("descriptor must be a JSON object")
    schema = data.get("schema", 1)
    if schema != 1:
        raise RecensError(f"unsupported descriptor schema: {schema!r}")
    slug = data.get("slug")
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise RecensError("descriptor slug must match [a-z0-9][a-z0-9-]{0,31}")

    runtime = data.get("runtime")
    if not isinstance(runtime, dict):
        raise RecensError("descriptor runtime must be an object")
    dockerfile = runtime.get("dockerfile", "Containerfile")
    target = runtime.get("target", "runtime")
    context = runtime.get("context", ".")
    if not all(isinstance(v, str) and v for v in (dockerfile, target, context)):
        raise RecensError("runtime dockerfile, target and context must be non-empty strings")
    context_path = _rel_under(project_dir / context, project_dir, "runtime context")
    dockerfile_path = _rel_under(project_dir / dockerfile, project_dir, "runtime dockerfile")
    port = runtime.get("port", 3000)
    try:
        port = int(port)
    except (TypeError, ValueError) as exc:
        raise RecensError("runtime port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise RecensError("runtime port must be between 1 and 65535")
    health = runtime.get("health", "/health")
    if not isinstance(health, str) or not health.startswith("/"):
        raise RecensError("runtime health must be an absolute path")
    user = str(runtime.get("user", "1000:1000"))
    if not USER_RE.match(user):
        raise RecensError("runtime user must be a user or uid optionally followed by :gid")
    uid_part = user.split(":", 1)[0]
    if uid_part == "0" or uid_part == "root":
        raise RecensError("runtime user must not be root")
    memory = str(runtime.get("memory", "512m"))
    cpus = str(runtime.get("cpus", "1.0"))
    uploads = bool(runtime.get("uploads", False))
    env = runtime.get("env") or {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise RecensError("runtime env must be a string-to-string object")
    leaks = leakguard.descriptor_secret_paths(data, leakguard.present_values())
    if leaks:
        raise RecensError(
            "descriptor contains secret material; remove it from recens.json: " + ", ".join(leaks)
        )

    lan = data.get("lan") or {}
    if not isinstance(lan, dict):
        raise RecensError("lan must be an object")
    lan_enabled = bool(lan.get("enabled", False))
    lan_port = lan.get("port")
    if lan_port is not None:
        try:
            lan_port = int(lan_port)
        except (TypeError, ValueError) as exc:
            raise RecensError("lan port must be an integer") from exc
        if not 1024 <= lan_port <= 65535:
            raise RecensError("lan port must be between 1024 and 65535")

    db = data.get("database") or {}
    if not isinstance(db, dict):
        raise RecensError("database must be an object")
    db_required = bool(db.get("required", False))
    migrate = _command(db.get("migrate"), "database.migrate")
    seed = _command(db.get("seed"), "database.seed")
    smoke = _command(db.get("smoke"), "database.smoke")
    schema_revision = db.get("schema_revision")
    if schema_revision is not None:
        schema_revision = str(schema_revision)

    return {
        "schema": 1,
        "slug": slug,
        "runtime": {
            "dockerfile": dockerfile,
            "context": context,
            "target": target,
            "port": port,
            "health": health,
            "user": user,
            "memory": memory,
            "cpus": cpus,
            "uploads": uploads,
            "env": env,
        },
        "lan": {"enabled": lan_enabled, "port": lan_port},
        "database": {
            "required": db_required,
            "migrate": migrate,
            "seed": seed,
            "smoke": smoke,
            "schema_revision": schema_revision,
        },
    }


def load_descriptor(paths: Paths, project_dir: Path) -> Dict[str, Any]:
    path = project_dir / DESCRIPTOR_NAME
    data = read_json(path, None)
    if data is None:
        raise RecensError(f"no {DESCRIPTOR_NAME} in {project_dir}")
    return validate_descriptor(data, project_dir)


def resolve_project(paths: Paths, value: str) -> tuple:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = paths.client_projects_root / candidate
    if not candidate.exists() or not candidate.is_dir():
        raise RecensError(f"project directory does not exist: {candidate}")
    root = paths.projects_root if not paths.in_devbox else paths.client_projects_root
    try:
        rel = candidate.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise RecensError(
            f"project must live under the projects root {root}: {candidate}"
        ) from exc
    if rel == ".":
        rel = ""
    return candidate.resolve(), rel


def add_app(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    project_value: str,
    *,
    check_ports: bool = True,
) -> Dict[str, Any]:
    project_dir, rel = resolve_project(paths, project_value)
    descriptor = load_descriptor(paths, project_dir)
    slug = descriptor["slug"]
    if slug in manifest.get("apps", {}):
        raise RecensError(f"application slug already registered: {slug}")
    lan_enabled = bool(descriptor["lan"]["enabled"])
    lan_address = paths.lan_address
    if lan_enabled and not lan_address:
        raise RecensError(
            "LAN exposure is enabled but no LAN address is configured; run 'recens up --lan-address <ip>' first"
        )
    requested = descriptor["lan"].get("port")
    port = pick_port(
        paths,
        manifest,
        podman,
        lan_address if lan_enabled else None,
        requested,
        check_free=check_ports,
    )
    app = {
        "slug": slug,
        "path": rel,
        "port": port,
        "lan_enabled": lan_enabled,
        "descriptor": descriptor,
        "db": db_names(slug),
        "current_iteration": None,
        "previous_iteration": None,
        "iterations": {},
        "resources": {},
        "pending": None,
    }
    manifest.setdefault("apps", {})[slug] = app
    ensure_app_secrets(paths, manifest, secrets, slug)
    save_manifest(paths, manifest)
    return app


def app_network_name(manifest: Dict[str, Any], app: Dict[str, Any]) -> str:
    return resource_name(manifest, f"{app['slug']}-net")


def testbox_name(manifest: Dict[str, Any], app: Dict[str, Any]) -> str:
    return resource_name(manifest, f"{app['slug']}-testbox")


def ingress_name(manifest: Dict[str, Any], app: Dict[str, Any]) -> str:
    return resource_name(manifest, f"{app['slug']}-ingress")


def uploads_volume_name(manifest: Dict[str, Any], app: Dict[str, Any]) -> str:
    return resource_name(manifest, f"{app['slug']}-uploads")


def descriptor_for_iteration(app: Dict[str, Any], iteration: Optional[str] = None) -> Dict[str, Any]:
    if iteration is None:
        iteration = app.get("current_iteration")
    if not iteration:
        raise RecensError(f"no deployed iteration for {app['slug']}")
    record = app.get("iterations", {}).get(iteration)
    if not record:
        raise RecensError(f"unknown iteration {iteration} for {app['slug']}")
    return record.get("descriptor") or app["descriptor"]


def remove_app(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    slug: str,
    *,
    purge: bool = False,
    on_phase: Optional[Callable[[str], None]] = None,
) -> None:
    def phase(name: str) -> None:
        if on_phase:
            on_phase(name)

    app = get_app(manifest, slug)
    if app.get("pending"):
        raise RecensError(
            f"{slug} has an unfinished deployment; run 'recens up' or 'recens deploy {slug}' to recover first"
        )
    phase("containers")
    resources = app.get("resources") or {}
    for key in ("ingress", "testbox"):
        item = resources.get(key)
        if item and podman.exists("container", item.get("id", "")):
            podman.rm_container(item["id"])
    phase("network")
    net = resources.get("network")
    if net:
        pg_id = manifest.get("core", {}).get("containers", {}).get("postgres", {}).get("id")
        if pg_id:
            podman.network_disconnect(net.get("name", net.get("id", "")), pg_id)
        if podman.exists("network", net.get("id", "")):
            podman.network_rm(net["id"])
    if purge:
        phase("data")
        db = app.get("db") or db_names(slug)
        app["db"] = db
        drop_app_databases(manifest, app, podman)
        uploads = resources.get("uploads")
        if uploads and podman.exists("volume", uploads.get("id", "")):
            podman.volume_rm(uploads["id"])
        for snapshot in (
            paths.snapshots_dir.glob(f"{slug}-*.dump")
            if paths.snapshots_dir.exists()
            else []
        ):
            try:
                snapshot.unlink()
            except OSError:
                pass
        if secrets.get("apps", {}).pop(slug, None) is not None:
            save_secrets(paths, secrets)
    phase("images")
    for record in app.get("iterations", {}).values():
        image_id = record.get("image_id")
        if image_id:
            img_labels = podman.image_labels(image_id)
            if (
                img_labels.get("io.recens-dev.installation") == manifest.get("installation_id")
                and img_labels.get("io.recens-dev.app") == slug
            ):
                podman.run(["image", "rm", image_id], check=False)
    ingress_config = paths.generated_dir / f"ingress-{slug}.conf"
    try:
        ingress_config.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    manifest.get("apps", {}).pop(slug, None)
    save_manifest(paths, manifest)
