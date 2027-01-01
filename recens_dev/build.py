from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import leakguard
from .apps import load_descriptor
from .config import Paths
from .podman import Podman
from .state import app_path, labels, save_manifest
from .util import RecensError, run, shell_join


def _git_info(project_dir: Path) -> tuple:
    try:
        rev = run(
            ["git", "-C", str(project_dir), "rev-parse", "HEAD"],
            check=True,
        ).stdout.decode().strip()
        status = run(
            ["git", "-C", str(project_dir), "status", "--porcelain"],
            check=True,
        ).stdout.decode()
        return rev or None, bool(status.strip())
    except RecensError:
        return None, True


def _new_iteration_id(app: Dict[str, Any]) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = f"{stamp}-{secrets.token_hex(3)}"
    while candidate in app.setdefault("iterations", {}):
        candidate = f"{stamp}-{secrets.token_hex(3)}"
    return candidate


def _resolve_runtime_paths(paths: Paths, app: Dict[str, Any], descriptor: Dict[str, Any]) -> tuple:
    project_dir = app_path(paths, app)
    runtime = descriptor["runtime"]
    root = project_dir.resolve()
    context = Path(runtime.get("context", "."))
    dockerfile = Path(runtime.get("dockerfile", "Containerfile"))
    context_path = context if context.is_absolute() else root / context
    dockerfile_path = dockerfile if dockerfile.is_absolute() else root / dockerfile
    try:
        context_path = context_path.resolve()
        dockerfile_path = dockerfile_path.resolve()
        context_path.relative_to(root)
        dockerfile_path.relative_to(root)
    except ValueError as exc:
        raise RecensError("runtime context and dockerfile must be inside the project directory") from exc
    if not context_path.is_dir():
        raise RecensError(f"runtime build context does not exist: {context_path}")
    if not dockerfile_path.is_file():
        raise RecensError(f"runtime dockerfile does not exist: {dockerfile_path}")
    return project_dir, context_path, dockerfile_path


def build_iteration(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    slug: str,
    *,
    on_phase: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    app = manifest["apps"].get(slug)
    if app is None:
        raise RecensError(f"unknown application: {slug}")
    project_dir = app_path(paths, app)
    if not project_dir.is_dir():
        raise RecensError(f"project directory is missing: {project_dir}")
    descriptor = load_descriptor(paths, project_dir)
    if descriptor["slug"] != slug:
        raise RecensError("descriptor slug changed; application identity is immutable")
    project_dir, context_path, dockerfile_path = _resolve_runtime_paths(paths, app, descriptor)
    leaks = leakguard.check_build_context(context_path, dockerfile_path, descriptor)
    if leaks:
        raise RecensError(
            "refusing to build: " + leakguard.format_leak_warning(f"the build context for {slug}", leaks)
        )
    iteration_id = _new_iteration_id(app)
    tag = f"recens-{slug}:{iteration_id}"
    label_map = labels(manifest, "image", slug=slug, iteration=iteration_id)
    if on_phase:
        on_phase("building")
    image_id = podman.build(
        context=str(context_path),
        dockerfile=str(dockerfile_path),
        target=descriptor["runtime"]["target"],
        tag=tag,
        labels=label_map,
    )
    item = podman.inspect("image", image_id) or {}
    image_text = json.dumps(item, sort_keys=True)
    if leakguard.check_image_text(image_text):
        podman.run(["image", "rm", image_id], check=False)
        raise RecensError(
            "built image contains provider key material; removed the image and refused to record the iteration"
        )
    if on_phase:
        on_phase("recording")
    rev, dirty = _git_info(project_dir)
    record = {
        "id": iteration_id,
        "image_id": image_id,
        "image_tag": tag,
        "git_revision": rev,
        "dirty": dirty,
        "schema_revision": descriptor["database"].get("schema_revision"),
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "status": "built",
        "descriptor": descriptor,
    }
    app.setdefault("iterations", {})[iteration_id] = record
    app["descriptor"] = descriptor
    save_manifest(paths, manifest)
    return record


def latest_iteration(app: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    iterations = list(app.get("iterations", {}).values())
    if not iterations:
        return None
    return sorted(iterations, key=lambda item: item.get("created_at", ""))[-1]


def prune_images(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    *,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    removed: List[Dict[str, Any]] = []
    for slug, app in manifest.get("apps", {}).items():
        iterations = app.get("iterations", {})
        current = app.get("current_iteration")
        ordered = sorted(iterations.values(), key=lambda item: item.get("created_at", ""), reverse=True)
        keep_ids = set()
        if current and current in iterations:
            keep_ids.add(current)
        for record in ordered:
            if len(keep_ids) >= 3:
                break
            keep_ids.add(record["id"])
        for record in ordered:
            iteration_id = record["id"]
            if iteration_id in keep_ids:
                continue
            image_id = record.get("image_id")
            if not image_id:
                continue
            image_labels = podman.image_labels(image_id)
            if (
                image_labels.get("io.recens-dev.installation") != manifest.get("installation_id")
                or image_labels.get("io.recens-dev.app") != slug
            ):
                continue
            candidate = {
                "slug": slug,
                "iteration": iteration_id,
                "image_id": image_id,
            }
            if dry_run:
                removed.append(candidate)
                continue
            proc = podman.run(["image", "rm", image_id], check=False)
            if proc.returncode != 0:
                continue
            removed.append(candidate)
            iterations.pop(iteration_id, None)
    if removed:
        save_manifest(paths, manifest)
    return removed
