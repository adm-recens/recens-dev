from __future__ import annotations

import ipaddress
import json
import os
import socket
from typing import Any, Dict, List, Optional, Tuple

from . import images
from .config import Paths
from .podman import Podman
from .util import RecensError


def _validate_ipv4(value: str) -> str:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError as exc:
        raise RecensError(f"invalid LAN address: {value}") from exc
    if addr.version != 4:
        raise RecensError(f"LAN address must be IPv4: {value}")
    if addr.is_loopback or addr.is_unspecified or addr.is_multicast:
        raise RecensError(f"LAN address must be a non-loopback, non-wildcard host address: {value}")
    return str(addr)


def detect_lan_address(paths: Paths, explicit: Optional[str] = None) -> str:
    candidate = explicit or paths.lan_address
    if candidate:
        return _validate_ipv4(candidate)
    if paths.in_devbox:
        raise RecensError(
            "LAN address is not configured; run 'recens up --lan-address <host-lan-ip>' on the host"
        )
    # Default-route source address without sending packets.
    host = socket.gethostname()
    for target in (("1.1.1.1", 80), ("8.8.8.8", 80)):
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.connect(target)
                addr = probe.getsockname()[0]
            finally:
                probe.close()
            if addr and not addr.startswith("127."):
                return _validate_ipv4(addr)
        except OSError:
            pass
    try:
        resolved = socket.gethostbyname(host)
        if resolved and not resolved.startswith("127."):
            return _validate_ipv4(resolved)
    except OSError:
        pass
    raise RecensError(
        "could not determine a non-loopback IPv4 LAN address; pass --lan-address"
    )


def _host_python(podman: Podman, code: str, *, timeout: float = 30.0) -> str:
    if not podman.image_id(images.PYTHON):
        raise RecensError(
            f"probe image is not present: {images.PYTHON}; run 'recens up' first"
        )
    proc = podman.run(
        [
            "run",
            "--rm",
            "--pull=never",
            "--network",
            "host",
            images.PYTHON,
            "python3",
            "-c",
            code,
        ],
        check=False,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise RecensError(f"host probe failed: {detail}")
    return proc.stdout.decode("utf-8", "replace").strip()


def host_python_json(podman: Podman, code: str, *, timeout: float = 30.0) -> Any:
    import base64

    wrapped = (
        "import base64,json\n"
        f"exec(base64.b64decode({base64.b64encode(code.encode()).decode()!r}))\n"
    )
    text = _host_python(podman, wrapped, timeout=timeout)
    if not text:
        return None
    try:
        return json.loads(text.strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001
        raise RecensError(f"invalid probe response: {text!r}") from exc


_BIND_CODE = r"""
import json, socket, sys
addr=ADDR
port=PORT
results=[]
for host in (["127.0.0.1", addr] if addr and addr != "127.0.0.1" else ["127.0.0.1"]):
    s=socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        results.append({"host": host, "free": True})
    except OSError as exc:
        results.append({"host": host, "free": False, "error": str(exc)})
    finally:
        s.close()
print(json.dumps(results))
"""


def port_bind_results(
    podman: Podman, lan_address: Optional[str], port: int
) -> List[Dict[str, Any]]:
    code = _BIND_CODE.replace("ADDR", repr(lan_address or "")).replace("PORT", str(int(port)))
    return list(host_python_json(podman, code, timeout=20) or [])


def host_port_free(podman: Podman, lan_address: Optional[str], port: int) -> bool:
    results = port_bind_results(podman, lan_address, port)
    return bool(results) and all(item.get("free") for item in results)


def host_http_ok(podman: Podman, url: str, *, timeout: float = 4.0) -> Tuple[bool, str]:
    code = (
        "import json,urllib.request\n"
        f"try:\n"
        f"    r=urllib.request.urlopen({url!r}, timeout={timeout})\n"
        f"    print(json.dumps({{'ok': True, 'status': r.status}}))\n"
        f"except Exception as e:\n"
        f"    print(json.dumps({{'ok': False, 'error': str(e)}}))\n"
    )
    try:
        result = host_python_json(podman, code, timeout=timeout + 10)
    except RecensError as exc:
        return False, str(exc)
    if isinstance(result, dict) and result.get("ok"):
        return True, str(result.get("status"))
    return False, str((result or {}).get("error", "HTTP check failed"))


_LISTEN_CODE = r"""
import json, socket, struct
target=PORT
def parse(path):
    out=[]
    try:
        lines=open(path).read().splitlines()[1:]
    except FileNotFoundError:
        return out
    for line in lines:
        parts=line.split()
        if len(parts) < 4 or parts[3] != '0A':
            continue
        try:
            local=parts[1]
            ip_hex, port_hex = local.rsplit(':', 1)
            port=int(port_hex, 16)
        except Exception:
            continue
        if port != target:
            continue
        if len(ip_hex) == 8:
            try:
                addr=socket.inet_ntoa(struct.pack('<I', int(ip_hex, 16)))
            except Exception:
                addr=ip_hex
        else:
            addr=ip_hex
        out.append(addr)
    return out
print(json.dumps(parse('/proc/net/tcp') + parse('/proc/net/tcp6')))
"""


def host_listener_addresses(podman: Podman, port: int) -> List[str]:
    code = _LISTEN_CODE.replace("PORT", str(int(port)))
    value = host_python_json(podman, code, timeout=20)
    if isinstance(value, list):
        return [str(x) for x in value]
    return []


def assert_explicit_bindings(
    podman: Podman, port: int, lan_address: Optional[str]
) -> List[str]:
    addresses = host_listener_addresses(podman, port)
    if not addresses:
        raise RecensError(f"no host listener found on port {port}")
    forbidden = {"0.0.0.0", "00000000000000000000000000000000", "::"}
    for addr in addresses:
        if addr in forbidden or addr == "*":
            raise RecensError(f"port {port} is bound to a wildcard address ({addr})")
    if "127.0.0.1" not in addresses:
        raise RecensError(f"port {port} is not bound to host loopback")
    if lan_address and lan_address not in addresses:
        raise RecensError(f"port {port} is not bound to LAN address {lan_address}")
    return addresses


def pick_port(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    lan_address: Optional[str],
    requested: Optional[int] = None,
    *,
    check_free: bool = True,
) -> int:
    used = {int(app["port"]) for app in manifest.get("apps", {}).values()}
    if requested is not None:
        port = int(requested)
        if port < 1024 or port > 65535:
            raise RecensError(f"invalid port: {port}")
        if port in used:
            raise RecensError(f"port {port} is already reserved by another application")
        if check_free and not host_port_free(podman, lan_address, port):
            raise RecensError(f"host port {port} is already in use")
        return port
    start, end = paths.port_range
    for port in range(start, end + 1):
        if port in used:
            continue
        if check_free and not host_port_free(podman, lan_address, port):
            continue
        return port
    raise RecensError(f"no free host port in range {start}-{end}")


def ensure_python_probe(podman: Podman) -> None:
    podman.ensure_image(images.PYTHON)


def ensure_network(
    podman: Podman,
    manifest: Dict[str, Any],
    *,
    key: str,
    name: str,
    internal: bool,
    app: Optional[Dict[str, Any]] = None,
) -> str:
    from .state import labels, resource_name, set_resource

    bucket = app.setdefault("resources", {}) if app is not None else manifest.setdefault("core", {}).setdefault("networks", {})
    existing = bucket.get(key)
    if existing and podman.exists("network", existing.get("id", "")):
        return str(existing["id"])
    if podman.exists("network", name):
        item = podman.inspect("network", name) or {}
        item_labels = item.get("Labels") or {}
        if item_labels.get("io.recens-dev.installation") != manifest.get("installation_id"):
            raise RecensError(f"network {name} exists but is not owned by this installation")
        net_id = str(item.get("Id") or item.get("ID") or name)
        bucket[key] = {"id": net_id, "name": name}
        return net_id
    label_map = labels(manifest, "network", slug=app["slug"] if app else None)
    net_id = podman.network_create(name, internal=internal, labels=label_map)
    bucket[key] = {"id": net_id, "name": name}
    return net_id


def ensure_core_networks(
    podman: Podman, manifest: Dict[str, Any]
) -> Tuple[str, str]:
    from .state import resource_name

    devbox = ensure_network(
        podman,
        manifest,
        key="devbox",
        name=resource_name(manifest, "devbox-net"),
        internal=False,
    )
    edge = ensure_network(
        podman,
        manifest,
        key="edge",
        name=resource_name(manifest, "edge-net"),
        internal=False,
    )
    return devbox, edge


def ensure_app_network(
    podman: Podman, manifest: Dict[str, Any], app: Dict[str, Any]
) -> str:
    from .state import resource_name

    return ensure_network(
        podman,
        manifest,
        key="network",
        name=resource_name(manifest, f"{app['slug']}-net"),
        internal=True,
        app=app,
    )


def ensure_volume(
    podman: Podman,
    manifest: Dict[str, Any],
    *,
    key: str,
    name: str,
    app: Optional[Dict[str, Any]] = None,
    label_kind: str = "volume",
) -> str:
    from .state import labels, set_resource

    if app is not None:
        bucket = app.setdefault("resources", {})
        existing = bucket.get(key)
    else:
        bucket = manifest.setdefault("core", {}).setdefault("volumes", {})
        existing = bucket.get(key)
    if existing and podman.exists("volume", existing.get("id", "")):
        return str(existing["id"])
    if podman.exists("volume", name):
        item = podman.inspect("volume", name) or {}
        item_labels = item.get("Labels") or {}
        if item_labels.get("io.recens-dev.installation") != manifest.get("installation_id"):
            raise RecensError(f"volume {name} exists but is not owned by this installation")
        vol_id = str(item.get("Name") or name)
        bucket[key] = {"id": vol_id, "name": name}
        return vol_id
    vol_id = podman.volume_create(name, labels(manifest, label_kind, slug=app["slug"] if app else None))
    bucket[key] = {"id": vol_id, "name": name}
    return vol_id
