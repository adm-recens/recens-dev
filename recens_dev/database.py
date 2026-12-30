from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

from . import images
from .config import Paths
from .podman import Podman
from .state import (
    labels,
    resource_name,
    set_resource,
)
from .util import RecensError


def quote_ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def quote_lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def pg_major(ref: str) -> int:
    match = re.search(r"postgres:(\d+)", ref)
    if not match:
        raise RecensError(f"cannot determine PostgreSQL major from image {ref}")
    return int(match.group(1))


def db_names(slug: str) -> Dict[str, str]:
    return {
        "dev_name": f"recens_{slug}_dev",
        "dev_role": f"recens_{slug}_dev",
        "test_name": f"recens_{slug}_test",
        "test_role": f"recens_{slug}_test",
    }


def _pg_name(manifest: Dict[str, Any]) -> str:
    return resource_name(manifest, "postgres")


def _pg_volume(manifest: Dict[str, Any]) -> str:
    return resource_name(manifest, "pgdata")


def pg_container(manifest: Dict[str, Any]) -> Optional[str]:
    item = manifest.get("core", {}).get("containers", {}).get("postgres")
    return item.get("id") if item else None


def volume_major(podman: Podman, image: str, volume: str) -> Optional[int]:
    proc = podman.run_oneshot(
        image,
        entrypoint="sh",
        argv=["-c", "cat /var/lib/postgresql/data/PG_VERSION 2>/dev/null || true"],
        extra=["-v", f"{volume}:/var/lib/postgresql/data:ro"],
    )
    text = proc.stdout.decode("utf-8", "replace").strip()
    if not text:
        return None
    try:
        return int(text.splitlines()[-1].strip())
    except ValueError:
        return None


def wait_ready(podman: Podman, container: str, timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        proc = podman.exec_capture(
            container,
            ["pg_isready", "-U", "postgres", "-d", "postgres"],
            check=False,
        )
        last = proc.stderr.decode("utf-8", "replace").strip() + proc.stdout.decode("utf-8", "replace").strip()
        if proc.returncode == 0:
            return
        time.sleep(0.5)
    raise RecensError(f"PostgreSQL did not become ready: {last}")


def ensure_postgres(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    podman: Podman,
    devbox_network: str,
) -> str:
    from .network import ensure_network

    image_id = podman.ensure_image(images.POSTGRES)
    vol_name = resource_name(manifest, "pgdata")
    vol = manifest.get("core", {}).get("volumes", {}).get("pgdata")
    if not vol or not podman.exists("volume", vol.get("id", vol_name)):
        vol_id = podman.volume_create(vol_name, labels(manifest, "pgdata"))
        set_resource(manifest, "volume", "pgdata", vol_id, vol_name)
        vol_name = vol_id or vol_name
    else:
        vol_name = vol.get("name") or vol_name

    existing_major = volume_major(podman, images.POSTGRES, vol_name)
    image_major = pg_major(images.POSTGRES)
    if existing_major is not None and existing_major != image_major:
        raise RecensError(
            f"PostgreSQL data volume is major {existing_major}, image is major {image_major}; "
            "perform an explicit dump/restore and use a new volume"
        )

    name = resource_name(manifest, "postgres")
    container = manifest.get("core", {}).get("containers", {}).get("postgres")
    container_ref = container.get("id") if container else None
    if container_ref and podman.exists("container", container_ref):
        if not podman.container_running(container_ref):
            podman.start_container(container_ref)
        wait_ready(podman, container_ref)
        return container_ref

    if podman.exists("container", name):
        existing = podman.inspect("container", name) or {}
        existing_labels = (existing.get("Config") or {}).get("Labels") or {}
        if existing_labels.get("io.recens-dev.installation") != manifest.get("installation_id"):
            raise RecensError(f"container {name} exists but is not owned by this installation")
        podman.rm_container(name)
    podman.ensure_image(images.POSTGRES)
    args = [
        "run",
        "-d",
        "--name",
        name,
        "--network",
        devbox_network,
        "--pull=never",
        "--restart=no",
        "--volume",
        f"{vol_name}:/var/lib/postgresql/data",
        "--env",
        "POSTGRES_USER=postgres",
        "--env",
        f"POSTGRES_PASSWORD={secrets['postgres_password']}",
    ]
    for key, value in labels(manifest, "postgres").items():
        args.extend(["--label", f"{key}={value}"])
    args.append(images.POSTGRES)
    podman.run(args, timeout=120)
    item = podman.inspect("container", name)
    if not item:
        raise RecensError("PostgreSQL container was not created")
    container_id = str(item.get("Id") or name)
    set_resource(manifest, "container", "postgres", container_id, name)
    wait_ready(podman, container_id)
    return container_id


def ensure_network_attachment(
    manifest: Dict[str, Any], podman: Podman, container: str, network: str
) -> None:
    item = podman.inspect("container", container) or {}
    networks = ((item.get("NetworkSettings") or {}).get("Networks") or {})
    if network in networks:
        return
    podman.network_connect(network, container)


def detach_network(podman: Podman, container: str, network: str) -> None:
    podman.network_disconnect(network, container)


def pg_ip(podman: Podman, manifest: Dict[str, Any], network_name: str) -> str:
    container = pg_container(manifest)
    if not container:
        raise RecensError("PostgreSQL container is not recorded in the manifest")
    ip = podman.container_ip(container, network_name)
    if not ip:
        raise RecensError(f"PostgreSQL has no address on network {network_name}")
    return ip


def _pg(manifest: Dict[str, Any], podman: Podman, sql: str, *, check: bool = True) -> str:
    container = pg_container(manifest)
    if not container:
        raise RecensError("PostgreSQL container is not recorded")
    proc = podman.exec_capture(
        container,
        ["psql", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-Atq"],
        input_data=sql.encode("utf-8"),
        check=check,
    )
    return proc.stdout.decode("utf-8", "replace")


def _role_exists(manifest: Dict[str, Any], podman: Podman, role: str) -> bool:
    text = _pg(manifest, podman, f"SELECT 1 FROM pg_roles WHERE rolname = {quote_lit(role)};").strip()
    return text == "1"


def _db_exists(manifest: Dict[str, Any], podman: Podman, db: str) -> bool:
    text = _pg(manifest, podman, f"SELECT 1 FROM pg_database WHERE datname = {quote_lit(db)};").strip()
    return text == "1"


def ensure_app_databases(
    paths: Paths,
    manifest: Dict[str, Any],
    secrets: Dict[str, Any],
    app: Dict[str, Any],
    podman: Podman,
) -> Dict[str, str]:
    from .state import ensure_app_secrets

    slug = app["slug"]
    names = db_names(slug)
    app["db"] = names
    secret = ensure_app_secrets(paths, manifest, secrets, slug)
    for suffix, password_key in (("dev", "dev_password"), ("test", "test_password")):
        role = names[f"{suffix}_role"]
        db = names[f"{suffix}_name"]
        password = secret[password_key]
        if not _role_exists(manifest, podman, role):
            sql = (
                f"CREATE ROLE {quote_ident(role)} LOGIN NOSUPERUSER NOCREATEDB "
                f"NOCREATEROLE NOINHERIT PASSWORD {quote_lit(password)};"
            )
            _pg(manifest, podman, sql)
        if not _db_exists(manifest, podman, db):
            _pg(
                manifest,
                podman,
                f"CREATE DATABASE {quote_ident(db)} OWNER {quote_ident(role)};",
            )
        _pg(manifest, podman, f"REVOKE ALL ON DATABASE {quote_ident(db)} FROM PUBLIC;")
    return names


def database_url(role: str, password: str, host: str, name: str) -> str:
    return f"postgresql://{role}:{password}@{host}:5432/{name}"


def test_db_url(
    app: Dict[str, Any],
    secrets: Dict[str, Any],
    pg_host: str,
) -> str:
    db = app["db"]
    secret = secrets["apps"][app["slug"]]
    return database_url(db["test_role"], secret["test_password"], pg_host, db["test_name"])


def dev_db_url(
    app: Dict[str, Any],
    secrets: Dict[str, Any],
    pg_host: str,
) -> str:
    db = app["db"]
    secret = secrets["apps"][app["slug"]]
    return database_url(db["dev_role"], secret["dev_password"], pg_host, db["dev_name"])


def reset_test_database(
    manifest: Dict[str, Any], app: Dict[str, Any], podman: Podman
) -> None:
    db = app["db"]
    name = db["test_name"]
    owner = db["test_role"]
    _pg(
        manifest,
        podman,
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = {quote_lit(name)} AND pid <> pg_backend_pid();",
        check=False,
    )
    _pg(manifest, podman, f"DROP DATABASE IF EXISTS {quote_ident(name)};")
    _pg(manifest, podman, f"CREATE DATABASE {quote_ident(name)} OWNER {quote_ident(owner)};")
    _pg(manifest, podman, f"REVOKE ALL ON DATABASE {quote_ident(name)} FROM PUBLIC;")


def snapshot_test_database(
    manifest: Dict[str, Any],
    app: Dict[str, Any],
    podman: Podman,
    path: Path,
) -> Path:
    container = pg_container(manifest)
    if not container:
        raise RecensError("PostgreSQL container is not recorded")
    name = app["db"]["test_name"]
    data = podman.exec_bytes(container, ["pg_dump", "-U", "postgres", "-Fc", "-d", name])
    if not data:
        raise RecensError("pg_dump produced an empty snapshot")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def restore_test_database(
    manifest: Dict[str, Any],
    app: Dict[str, Any],
    podman: Podman,
    path: Path,
) -> None:
    if not path.exists():
        raise RecensError(f"snapshot does not exist: {path}")
    reset_test_database(manifest, app, podman)
    container = pg_container(manifest)
    if not container:
        raise RecensError("PostgreSQL container is not recorded")
    name = app["db"]["test_name"]
    proc = podman.exec_capture(
        container,
        ["pg_restore", "-U", "postgres", "-d", name, "--exit-on-error"],
        input_data=path.read_bytes(),
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise RecensError(f"pg_restore failed: {detail}")


def drop_app_databases(
    manifest: Dict[str, Any], app: Dict[str, Any], podman: Podman
) -> None:
    db = app.get("db") or db_names(app["slug"])
    for key in ("test_name", "dev_name"):
        name = db[key]
        _pg(
            manifest,
            podman,
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname = {quote_lit(name)} AND pid <> pg_backend_pid();",
            check=False,
        )
        _pg(manifest, podman, f"DROP DATABASE IF EXISTS {quote_ident(name)};", check=False)
    for key in ("test_role", "dev_role"):
        _pg(manifest, podman, f"DROP ROLE IF EXISTS {quote_ident(db[key])};", check=False)
