from __future__ import annotations

import fcntl
import os
import secrets as pysecrets
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

from .config import Paths
from .redaction import register_secret_tree
from .util import RecensError, ensure_dir, read_json, write_json_atomic


MANIFEST_SCHEMA = 1
SECRETS_SCHEMA = 1

LABEL_INSTALL = "io.recens-dev.installation"
LABEL_APP = "io.recens-dev.app"
LABEL_KIND = "io.recens-dev.kind"
LABEL_ITERATION = "io.recens-dev.iteration"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_installation_id() -> str:
    return str(uuid.uuid4())


def new_manifest(installation_id: str) -> Dict[str, Any]:
    return {
        "schema": MANIFEST_SCHEMA,
        "installation_id": installation_id,
        "created_at": now_iso(),
        "capability": {
            "mode": "unknown",
            "podman_server": None,
            "probed_at": None,
            "lan_address": None,
        },
        "core": {
            "networks": {},
            "containers": {},
            "volumes": {},
            "images": {},
        },
        "apps": {},
    }


def new_secrets(installation_id: str) -> Dict[str, Any]:
    return {
        "schema": SECRETS_SCHEMA,
        "installation_id": installation_id,
        "postgres_password": pysecrets.token_hex(24),
        "apps": {},
    }


@contextmanager
def lock(paths: Paths) -> Iterator[None]:
    ensure_dir(paths.state_dir)
    handle = paths.lock_file.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


@contextmanager
def locked(paths: Paths) -> Iterator[None]:
    with lock(paths):
        yield


def load_manifest(paths: Paths, *, required: bool = True) -> Optional[Dict[str, Any]]:
    data = read_json(paths.manifest_file, None)
    if data is None:
        if required:
            raise RecensError(
                f"no harness manifest at {paths.manifest_file}; run 'recens up' first"
            )
        return None
    if data.get("schema") != MANIFEST_SCHEMA:
        raise RecensError(
            f"unsupported manifest schema {data.get('schema')!r} in {paths.manifest_file}"
        )
    return data


def save_manifest(paths: Paths, manifest: Dict[str, Any]) -> None:
    manifest["schema"] = MANIFEST_SCHEMA
    write_json_atomic(paths.manifest_file, manifest, mode=0o600)


def load_secrets(paths: Paths, *, required: bool = True) -> Optional[Dict[str, Any]]:
    data = read_json(paths.secrets_file, None)
    if data is None:
        if required:
            raise RecensError(
                f"no secrets file at {paths.secrets_file}; refusing to regenerate credentials"
            )
        return None
    if data.get("schema") != SECRETS_SCHEMA:
        raise RecensError(
            f"unsupported secrets schema {data.get('schema')!r} in {paths.secrets_file}"
        )
    register_secret_tree(data)
    return data


def save_secrets(paths: Paths, secrets: Dict[str, Any]) -> None:
    secrets["schema"] = SECRETS_SCHEMA
    register_secret_tree(secrets)
    write_json_atomic(paths.secrets_file, secrets, mode=0o600)


def init_state(paths: Paths) -> Dict[str, Any]:
    paths.ensure_state_dirs()
    manifest = load_manifest(paths, required=False)
    secrets = load_secrets(paths, required=False)
    if manifest is None:
        if secrets is not None:
            raise RecensError(
                f"secrets exist at {paths.secrets_file} but manifest is missing; "
                "refusing to create a new installation"
            )
        installation_id = new_installation_id()
        manifest = new_manifest(installation_id)
        secrets = new_secrets(installation_id)
        save_secrets(paths, secrets)
        save_manifest(paths, manifest)
        return manifest
    if secrets is None:
        raise RecensError(
            f"manifest exists but secrets are missing at {paths.secrets_file}; "
            "refusing to regenerate database credentials"
        )
    if secrets.get("installation_id") != manifest.get("installation_id"):
        raise RecensError("manifest and secrets installation ids do not match")
    return manifest


def short_install(manifest: Dict[str, Any]) -> str:
    return str(manifest["installation_id"]).replace("-", "")[:8]


def resource_name(manifest: Dict[str, Any], kind: str, slug: Optional[str] = None) -> str:
    base = f"recens-{short_install(manifest)}"
    if slug:
        return f"{base}-{slug}-{kind}"
    return f"{base}-{kind}"


def labels(
    manifest: Dict[str, Any],
    kind: str,
    *,
    slug: Optional[str] = None,
    iteration: Optional[str] = None,
) -> Dict[str, str]:
    result = {
        LABEL_INSTALL: str(manifest["installation_id"]),
        LABEL_KIND: kind,
    }
    if slug:
        result[LABEL_APP] = slug
    if iteration:
        result[LABEL_ITERATION] = iteration
    return result


def label_args(label_map: Dict[str, str]) -> list:
    args = []
    for key, value in label_map.items():
        args.extend(["--label", f"{key}={value}"])
    return args


def ensure_app_secrets(
    paths: Paths, manifest: Dict[str, Any], secrets: Dict[str, Any], slug: str
) -> Dict[str, str]:
    entry = secrets.setdefault("apps", {}).get(slug)
    if entry is None:
        entry = {
            "dev_password": pysecrets.token_hex(24),
            "test_password": pysecrets.token_hex(24),
        }
        secrets["apps"][slug] = entry
        save_secrets(paths, secrets)
    return entry


def app_path(paths: Paths, app: Dict[str, Any]) -> Path:
    return paths.project_path(app["path"])


def get_app(manifest: Dict[str, Any], slug: str) -> Dict[str, Any]:
    app = manifest.get("apps", {}).get(slug)
    if app is None:
        raise RecensError(f"unknown application: {slug}")
    return app


def resource(manifest: Dict[str, Any], kind: str, key: str) -> Optional[Dict[str, Any]]:
    core = manifest.get("core", {})
    buckets = {
        "container": "containers",
        "network": "networks",
        "volume": "volumes",
        "image": "images",
    }
    bucket = core.get(buckets.get(kind, kind), {})
    return bucket.get(key)


def set_resource(
    manifest: Dict[str, Any],
    kind: str,
    key: str,
    resource_id: str,
    name: str,
) -> None:
    buckets = {
        "container": "containers",
        "network": "networks",
        "volume": "volumes",
        "image": "images",
    }
    core = manifest.setdefault("core", {})
    bucket = core.setdefault(buckets.get(kind, kind), {})
    bucket[key] = {"id": resource_id, "name": name}


def remove_resource(manifest: Dict[str, Any], kind: str, key: str) -> None:
    buckets = {
        "container": "containers",
        "network": "networks",
        "volume": "volumes",
        "image": "images",
    }
    manifest.setdefault("core", {}).setdefault(
        buckets.get(kind, kind), {}
    ).pop(key, None)


def constants() -> Dict[str, Any]:
    return {
        "manifest_schema": MANIFEST_SCHEMA,
        "secrets_schema": SECRETS_SCHEMA,
        "os": os.name,
    }
