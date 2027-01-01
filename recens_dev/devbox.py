from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import eventlog, images, leakguard, providers
from .config import Paths
from .database import dev_db_url, ensure_app_databases, pg_ip
from .network import ensure_core_networks, ensure_volume
from .podman import Podman
from .session_helper import init_session, sessions_root
from .state import labels, resource_name, set_resource, short_install
from .util import RecensError, ensure_dir, run


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def repo_hash() -> str:
    root = repo_root()
    digest = hashlib.sha256()
    paths: List[Path] = []
    entry = root / "recens"
    if entry.exists():
        paths.append(entry)
    for directory in (root / "recens_dev", root / "devbox"):
        if directory.exists():
            for path in sorted(directory.rglob("*")):
                if not path.is_file():
                    continue
                if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
                    continue
                paths.append(path)
    for path in sorted(set(paths)):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def devbox_image_tag(manifest: Dict[str, Any]) -> str:
    return f"recens-devbox-{short_install(manifest)}:{repo_hash()[:12]}"


def host_socket() -> Path:
    override = os.environ.get("RECENS_HOST_SOCKET")
    if override:
        return Path(override)
    candidates: List[Path] = []
    host = os.environ.get("CONTAINER_HOST")
    if host and host.startswith("unix://"):
        candidates.append(Path(host[len("unix://"):]))
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    candidates.append(Path(runtime) / "podman" / "podman.sock")
    candidates.append(Path(f"/run/user/{os.getuid()}/podman/podman.sock"))
    candidates.append(Path("/run/podman/podman.sock"))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise RecensError(
        "could not find the host rootless Podman socket; set CONTAINER_HOST or XDG_RUNTIME_DIR"
    )


def ensure_devbox_image(
    paths: Paths, manifest: Dict[str, Any], podman: Podman
) -> str:
    tag = devbox_image_tag(manifest)
    existing = podman.image_id(tag)
    if existing:
        set_resource(manifest, "image", "devbox", existing, tag)
        return existing
    if paths.in_devbox:
        raise RecensError(
            f"devbox image {tag} is missing and cannot be built from inside the devbox"
        )
    root = repo_root()
    containerfile = root / "devbox" / "Containerfile"
    if not containerfile.is_file():
        raise RecensError(f"devbox Containerfile is missing: {containerfile}")
    uid = os.getuid()
    gid = os.getgid()
    image_id = podman.build(
        context=str(root),
        dockerfile=str(containerfile),
        target=None,
        tag=tag,
        labels=labels(manifest, "devbox-image"),
        build_args={
            "BASE_IMAGE": images.DEVBOX_BASE,
            "DEVBOX_UID": str(uid),
            "DEVBOX_GID": str(gid),
            "PODMAN_REMOTE_VERSION": images.PODMAN_REMOTE_VERSION,
        },
        pull="missing",
    )
    set_resource(manifest, "image", "devbox", image_id, tag)
    return image_id


def _container_has_provider_keys(podman: Podman, ref: str) -> bool:
    item = podman.inspect("container", ref) or {}
    env = ((item.get("Config") or {}).get("Env") or [])
    return bool(providers.provider_env_names_in_values([str(value) for value in env]))


def _devbox_state_volumes(podman: Podman, manifest: Dict[str, Any]) -> Dict[str, str]:
    volumes: Dict[str, str] = {}
    state_kinds = {
        "devbox_config": (".config/opencode", "devbox-config"),
        "devbox_chromium": (".config/chromium", "devbox-chromium"),
        "devbox_data": (".local/share/opencode", "devbox-data"),
        "devbox_cache": (".cache", "devbox-cache"),
        "devbox_state_dir": (".local/state", "devbox-state"),
    }
    for key, (_relative, kind) in state_kinds.items():
        volumes[key] = ensure_volume(
            podman,
            manifest,
            key=key,
            name=resource_name(manifest, kind),
            label_kind=kind,
        )
    return volumes


def _migrate_legacy_devbox_state(
    podman: Podman,
    manifest: Dict[str, Any],
    image_id: str,
    volumes: Dict[str, str],
) -> None:
    core = manifest.setdefault("core", {})
    if core.get("devbox_state_migrated"):
        return
    legacy = (core.get("volumes") or {}).get("devbox_home")
    old_volume = legacy.get("id") if isinstance(legacy, dict) else None
    if not old_volume or not podman.exists("volume", old_volume):
        return
    script = (
        "set -e; "
        "for pair in "
        "'.config/opencode:/home/devbox/.config/opencode' "
        "'.config/chromium:/home/devbox/.config/chromium' "
        "'.local/share/opencode:/home/devbox/.local/share/opencode' "
        "'.cache:/home/devbox/.cache' "
        "'.local/state:/home/devbox/.local/state'; do "
        "src=/old/${pair%%:*}; dst=${pair##*:}; "
        "mkdir -p \"$dst\"; "
        "if [ -d \"$src\" ]; then cp -a \"$src/.\" \"$dst/\" 2>/dev/null || true; fi; "
        "done"
    )
    args = [
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--userns=keep-id",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--security-opt",
        "label=disable",
        "--entrypoint",
        "/bin/sh",
        "--volume",
        f"{old_volume}:/old:ro",
        "--volume",
        f"{volumes['devbox_config']}:/home/devbox/.config/opencode",
        "--volume",
        f"{volumes['devbox_chromium']}:/home/devbox/.config/chromium",
        "--volume",
        f"{volumes['devbox_data']}:/home/devbox/.local/share/opencode",
        "--volume",
        f"{volumes['devbox_cache']}:/home/devbox/.cache",
        "--volume",
        f"{volumes['devbox_state_dir']}:/home/devbox/.local/state",
        image_id,
        "-c",
        script,
    ]
    proc = podman.run(args, check=False, timeout=120)
    if proc.returncode == 0:
        core["devbox_state_migrated"] = True
        eventlog.emit(
            "action",
            message="migrated legacy devbox opencode state to split volumes",
            data={"legacy_volume": old_volume},
        )
    else:
        eventlog.emit(
            "warning",
            level="warn",
            message="could not migrate legacy devbox opencode state; continuing with fresh state",
            data={"legacy_volume": old_volume},
        )


def ensure_devbox(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
) -> str:
    devbox_net, _ = ensure_core_networks(podman, manifest)
    image_id = ensure_devbox_image(paths, manifest, podman)
    volumes = _devbox_state_volumes(podman, manifest)
    sessions = sessions_root(paths, manifest)
    ensure_dir(sessions, mode=0o700)
    manifest.setdefault("core", {})["session_root"] = str(sessions)
    _migrate_legacy_devbox_state(podman, manifest, image_id, volumes)
    name = resource_name(manifest, "devbox")
    recorded = manifest.get("core", {}).get("containers", {}).get("devbox")
    if recorded and podman.exists("container", recorded.get("id", "")):
        item = podman.inspect("container", recorded["id"]) or {}
        running = podman.container_running(recorded["id"])
        same_image = str(item.get("Image") or "") == str(image_id)
        if _container_has_provider_keys(podman, recorded["id"]):
            podman.rm_container(recorded["id"])
        elif running and same_image:
            return str(recorded["id"])
        elif not same_image:
            podman.rm_container(recorded["id"])
        elif not running:
            podman.start_container(recorded["id"])
            return str(recorded["id"])
    elif podman.exists("container", name):
        item = podman.inspect("container", name) or {}
        item_labels = (item.get("Config") or {}).get("Labels") or {}
        if item_labels.get("io.recens-dev.installation") != manifest.get("installation_id"):
            raise RecensError(f"container {name} exists but is not owned by this installation")
        podman.rm_container(name)

    paths.ensure_config_dir()
    paths.ensure_state_dirs()
    ensure_dir(paths.projects_root)
    socket = host_socket()
    uid = os.getuid()
    gid = os.getgid()
    host_projects = str(paths.projects_root.resolve())
    args = [
        "run",
        "-d",
        "--name",
        name,
        "--hostname",
        "devbox",
        "--network",
        devbox_net,
        "--pull=never",
        "--userns=keep-id",
        "--user",
        f"{uid}:{gid}",
        "--security-opt",
        "label=disable",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--volume",
        f"{host_projects}:/projects",
    ]
    if host_projects != "/projects":
        args.extend(["--volume", f"{host_projects}:{host_projects}"])
    args.extend([
        "--volume",
        f"{volumes['devbox_config']}:/home/devbox/.config/opencode",
        "--volume",
        f"{volumes['devbox_chromium']}:/home/devbox/.config/chromium",
        "--volume",
        f"{volumes['devbox_data']}:/home/devbox/.local/share/opencode",
        "--volume",
        f"{volumes['devbox_cache']}:/home/devbox/.cache",
        "--volume",
        f"{volumes['devbox_state_dir']}:/home/devbox/.local/state",
        "--volume",
        f"{sessions}:/attachments:ro",
        "--volume",
        f"{paths.state_dir}:{paths.state_dir}",
        "--volume",
        f"{paths.config_dir}:{paths.config_dir}",
        "--volume",
        f"{socket}:/run/podman/podman.sock",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=256m",
        "--env",
        "HOME=/home/devbox",
        "--env",
        f"RECENS_CONFIG={paths.config_file}",
        "--env",
        f"RECENS_STATE={paths.state_dir}",
        "--env",
        f"RECENS_PROJECTS_ROOT={host_projects}",
        "--env",
        "RECENS_CLIENT_PROJECTS_ROOT=/projects",
        "--env",
        "RECENS_IN_DEVBOX=1",
        "--env",
        "CONTAINER_HOST=unix:///run/podman/podman.sock",
    ])
    for key, value in labels(manifest, "devbox").items():
        args.extend(["--label", f"{key}={value}"])
    args.append(image_id)
    podman.run(args, timeout=120)
    item = podman.inspect("container", name) or {}
    container_id = str(item.get("Id") or name)
    set_resource(manifest, "container", "devbox", container_id, name)
    return container_id


def work(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    slug: str,
    *,
    model: Optional[str] = None,
) -> int:
    app = manifest.get("apps", {}).get(slug)
    if app is None:
        raise RecensError(f"unknown application: {slug}")
    container = manifest.get("core", {}).get("containers", {}).get("devbox", {}).get("id")
    if not container or not podman.exists("container", container):
        raise RecensError("devbox is not running; run 'recens up'")
    if not podman.container_running(container):
        raise RecensError("devbox is stopped; run 'recens up'")
    present = providers.present_env()
    if not present:
        if paths.in_devbox:
            raise RecensError(
                "no provider API key in this environment; provider keys are forwarded from the host, "
                f"so run 'recens work {slug}' on the host"
            )
        raise RecensError(
            "no provider API key in the host environment; export OPENROUTER_API_KEY, "
            "MOONSHOT_API_KEY, or GEMINI_API_KEY and rerun 'recens work " + slug + "'"
        )
    model = model.strip() if model else None
    ensure_app_databases(paths, manifest, secrets, app, podman)
    dev_net = resource_name(manifest, "devbox-net")
    host = pg_ip(podman, manifest, dev_net)
    url = dev_db_url(app, secrets, host)
    project = paths.client_projects_root / app["path"] if paths.in_devbox else paths.projects_root / app["path"]
    child_env = providers.sanitized_env()
    child_env["DATABASE_URL"] = url
    child_env.update(present)
    eventlog.emit(
        "action",
        message=f"work session started for {slug}",
        data={"providers": providers.present_slugs(), "project": app["path"], "model": model},
    )
    helper = init_session(paths, manifest)
    if helper is not None:
        helper.start()
        child_env["RECENS_CLIPBOARD_SOCKET"] = str(helper.socket_path)
    rc = 0
    try:
        opencode_argv = ["opencode"] + (["--model", model] if model else [])
        if paths.in_devbox:
            proc = run(
                opencode_argv,
                capture=False,
                check=False,
                env=child_env,
                allow_provider_env=True,
                cwd=str(project),
            )
            rc = proc.returncode
        else:
            args = ["exec", "-it", "--env", "DATABASE_URL"]
            if helper is not None:
                args.extend(["--env", f"RECENS_CLIPBOARD_SOCKET={helper.socket_path}"])
            for name in present:
                args.extend(["--env", name])
            args.extend(
                [
                    "--workdir",
                    f"/projects/{app['path']}" if app["path"] else "/projects",
                    container,
                    *opencode_argv,
                ]
            )
            proc = podman.run(
                args,
                capture=False,
                check=False,
                env=child_env,
                allow_provider_env=True,
            )
            rc = proc.returncode
    finally:
        if helper is not None:
            helper.stop()
        leaks = leakguard.scan_tree(project, list(present.values()))
        if leaks:
            message = leakguard.format_leak_warning(f"project '{slug}'", leaks)
            print(f"recens: warning: {message}", file=sys.stderr)
            eventlog.emit(
                "leak.detected",
                level="error",
                message=message,
                status="warning",
                data={"scope": slug, "paths": leaks[:50]},
            )
    return rc

def open_session(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    target: Optional[str] = None,
    *,
    model: Optional[str] = None,
) -> int:
    container = manifest.get("core", {}).get("containers", {}).get("devbox", {}).get("id")
    if not container or not podman.exists("container", container):
        raise RecensError("devbox is not running; run 'recens up'")
    if not podman.container_running(container):
        raise RecensError("devbox is stopped; run 'recens up'")
    present = providers.present_env()
    if not present:
        if paths.in_devbox:
            raise RecensError(
                "no provider API key in this environment; provider keys are forwarded from the host, "
                "so run 'recens open' on the host"
            )
        raise RecensError(
            "no provider API key in the host environment; export OPENROUTER_API_KEY, "
            "MOONSHOT_API_KEY, or GEMINI_API_KEY and rerun 'recens open'"
        )
    model = model.strip() if model else None
    root_client = Path(paths.client_projects_root).resolve()
    if target:
        candidate = Path(target).expanduser()
        if not candidate.is_absolute():
            candidate = root_client / candidate
        try:
            resolved = candidate.resolve()
            rel = resolved.relative_to(root_client)
        except (OSError, ValueError) as exc:
            raise RecensError(
                f"working directory must be inside the projects root {paths.client_projects_root}: {target}"
            ) from exc
        if not resolved.is_dir():
            raise RecensError(f"working directory does not exist: {target}")
        rel_text = rel.as_posix()
        if rel_text == ".":
            rel_text = ""
        scan_root = paths.project_path(rel_text)
        container_workdir = str(resolved) if paths.in_devbox else f"/projects/{rel_text}" if rel_text else "/projects"
    else:
        try:
            cwd = Path.cwd().resolve()
            rel = cwd.relative_to(root_client)
        except (OSError, ValueError) as exc:
            raise RecensError(
                f"current working directory must be inside the projects root {paths.client_projects_root}; "
                "cd under it or pass an explicit PATH argument"
            ) from exc
        rel_text = rel.as_posix()
        if rel_text == ".":
            rel_text = ""
        scan_root = paths.project_path(rel_text)
        container_workdir = str(cwd) if paths.in_devbox else f"/projects/{rel_text}" if rel_text else "/projects"

    child_env = providers.sanitized_env()
    child_env.update(present)
    eventlog.emit(
        "action",
        message="open session started",
        data={
            "providers": providers.present_slugs(),
            "working_directory": rel_text or ".",
            "model": model,
        },
    )
    helper = init_session(paths, manifest)
    if helper is not None:
        helper.start()
        child_env["RECENS_CLIPBOARD_SOCKET"] = str(helper.socket_path)
    rc = 0
    try:
        opencode_argv = ["opencode"] + (["--model", model] if model else [])
        if paths.in_devbox:
            proc = run(
                opencode_argv,
                capture=False,
                check=False,
                env=child_env,
                allow_provider_env=True,
                cwd=str(scan_root),
            )
            rc = proc.returncode
        else:
            args = ["exec", "-it"]
            if helper is not None:
                args.extend(["--env", f"RECENS_CLIPBOARD_SOCKET={helper.socket_path}"])
            for name in present:
                args.extend(["--env", name])
            args.extend(["--workdir", container_workdir, container, *opencode_argv])
            proc = podman.run(
                args,
                capture=False,
                check=False,
                env=child_env,
                allow_provider_env=True,
            )
            rc = proc.returncode
    finally:
        if helper is not None:
            helper.stop()
        leaks = leakguard.scan_tree(Path(scan_root), list(present.values()))
        if leaks:
            message = leakguard.format_leak_warning(
                f"working directory '{rel_text or os.path.basename(str(scan_root))}'", leaks
            )
            print(f"recens: warning: {message}", file=sys.stderr)
            eventlog.emit(
                "leak.detected",
                level="error",
                message=message,
                status="warning",
                data={"scope": rel_text or ".", "paths": leaks[:50]},
            )
    return rc
