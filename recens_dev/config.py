from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from .util import RecensError, ensure_dir, read_json, write_json_atomic


CONFIG_SCHEMA = 1


def _xdg_dir(env_name: str, fallback: str) -> Path:
    value = os.environ.get(env_name)
    if value:
        return Path(value).expanduser()
    return Path(fallback).expanduser()


def defaults() -> Dict[str, Any]:
    return {
        "schema": CONFIG_SCHEMA,
        "projects_root": str(Path("~/Projects").expanduser()),
        "lan_address": None,
        "port_range": [18000, 18999],
    }


@dataclass
class Paths:
    config_file: Path
    config_dir: Path
    state_dir: Path
    manifest_file: Path
    secrets_file: Path
    generated_dir: Path
    snapshots_dir: Path
    logs_dir: Path
    log_file: Path
    lock_file: Path
    projects_root: Path
    client_projects_root: Path
    in_devbox: bool
    lan_address: Optional[str]
    port_range: tuple

    def ensure_state_dirs(self) -> None:
        ensure_dir(self.state_dir)
        ensure_dir(self.generated_dir)
        ensure_dir(self.snapshots_dir)
        ensure_dir(self.logs_dir)

    def ensure_config_dir(self) -> None:
        ensure_dir(self.config_dir)

    def project_path(self, relative: str) -> Path:
        root = self.client_projects_root if self.in_devbox else self.projects_root
        return root / relative if relative else root

    def host_project_path(self, relative: str) -> Path:
        return self.projects_root / relative if relative else self.projects_root

    def client_to_host(self, path: Path) -> Path:
        if not self.in_devbox:
            return path
        try:
            rel = path.resolve().relative_to(self.client_projects_root.resolve())
        except ValueError:
            return path
        return self.projects_root / rel


def config_paths(
    *,
    config: Optional[str] = None,
    state: Optional[str] = None,
    projects_root: Optional[str] = None,
    lan_address: Optional[str] = None,
) -> Paths:
    config_file = Path(
        config
        or os.environ.get("RECENS_CONFIG")
        or (_xdg_dir("XDG_CONFIG_HOME", "~/.config") / "recens-dev" / "config.json")
    ).expanduser()
    state_dir = Path(
        state
        or os.environ.get("RECENS_STATE")
        or (_xdg_dir("XDG_STATE_HOME", "~/.local/state") / "recens-dev")
    ).expanduser()
    in_devbox = os.environ.get("RECENS_IN_DEVBOX") == "1"
    data = read_json(config_file, None) or {}
    merged = defaults()
    if isinstance(data, dict):
        merged.update(data)
    if projects_root:
        merged["projects_root"] = str(Path(projects_root).expanduser())
    elif os.environ.get("RECENS_PROJECTS_ROOT"):
        merged["projects_root"] = os.environ["RECENS_PROJECTS_ROOT"]
    if lan_address:
        merged["lan_address"] = lan_address
    elif os.environ.get("RECENS_LAN_ADDRESS"):
        merged["lan_address"] = os.environ["RECENS_LAN_ADDRESS"]
    host_root = Path(str(merged["projects_root"])).expanduser()
    client_root = Path(
        os.environ.get("RECENS_CLIENT_PROJECTS_ROOT")
        or ("/projects" if in_devbox else str(host_root))
    ).expanduser()
    ports = merged.get("port_range") or [18000, 18999]
    return Paths(
        config_file=config_file,
        config_dir=config_file.parent,
        state_dir=state_dir,
        manifest_file=state_dir / "manifest.json",
        secrets_file=state_dir / "secrets.json",
        generated_dir=state_dir / "generated",
        snapshots_dir=state_dir / "snapshots",
        logs_dir=state_dir / "logs",
        log_file=state_dir / "logs" / "events.jsonl",
        lock_file=state_dir / ".lock",
        projects_root=host_root,
        client_projects_root=client_root,
        in_devbox=in_devbox,
        lan_address=merged.get("lan_address"),
        port_range=(int(ports[0]), int(ports[1])),
    )


def load_config(paths: Paths) -> Dict[str, Any]:
    data = read_json(paths.config_file, None)
    merged = defaults()
    if isinstance(data, dict):
        merged.update(data)
    merged["projects_root"] = str(paths.projects_root)
    if paths.lan_address:
        merged["lan_address"] = paths.lan_address
    return merged


def save_config(paths: Paths, config: Dict[str, Any]) -> None:
    payload = defaults()
    payload.update(config)
    payload["schema"] = CONFIG_SCHEMA
    if payload.get("projects_root"):
        payload["projects_root"] = str(Path(str(payload["projects_root"])).expanduser())
    paths.ensure_config_dir()
    write_json_atomic(paths.config_file, payload, mode=0o600)


def ensure_config(paths: Paths) -> Dict[str, Any]:
    data = read_json(paths.config_file, None)
    if data is None:
        data = defaults()
        data["projects_root"] = str(paths.projects_root)
        if paths.lan_address:
            data["lan_address"] = paths.lan_address
        save_config(paths, data)
    else:
        data = load_config(paths)
    if data.get("schema") not in (None, CONFIG_SCHEMA):
        raise RecensError(
            f"unsupported config schema {data.get('schema')!r} in {paths.config_file}"
        )
    return data
