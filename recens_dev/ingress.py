from __future__ import annotations

import json
import secrets
import socket
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import images
from .config import Paths
from .network import (
    assert_explicit_bindings,
    host_http_ok,
    host_python_json,
    pick_port,
)
from .podman import Podman
from .state import labels, resource_name
from .util import RecensError


def host_default_gateway(podman: Podman) -> Optional[str]:
    code = (
        "import json, socket, struct\n"
        "gw=None\n"
        "for line in open('/proc/net/route').read().splitlines()[1:]:\n"
        "    p=line.split()\n"
        "    if len(p) > 2 and p[1] == '00000000':\n"
        "        try:\n"
        "            gw=socket.inet_ntoa(struct.pack('<I', int(p[2], 16)))\n"
        "            break\n"
        "        except Exception:\n"
        "            pass\n"
        "print(json.dumps({'gateway': gw}))\n"
    )
    result = host_python_json(podman, code, timeout=20)
    if isinstance(result, dict):
        return result.get("gateway")
    return None


def _probe_code(targets: Dict[str, str], timeout: float = 1.5) -> str:
    return (
        "import json, socket\n"
        f"targets={targets!r}\n"
        f"timeout={timeout!r}\n"
        "out={}\n"
        "for name, value in targets.items():\n"
        "    host, port = value.rsplit(':', 1)\n"
        "    s=socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "    s.settimeout(timeout)\n"
        "    try:\n"
        "        s.connect((host, int(port)))\n"
        "        out[name]={'connected': True, 'target': value}\n"
        "    except Exception as exc:\n"
        "        out[name]={'connected': False, 'target': value, 'error': type(exc).__name__}\n"
        "    finally:\n"
        "        s.close()\n"
        "print(json.dumps(out))\n"
    )


def probe_egress(
    podman: Podman, network: str, targets: Dict[str, str], *, timeout: float = 1.5
) -> Dict[str, Any]:
    code = _probe_code(targets, timeout=timeout)
    proc = podman.run_oneshot(
        images.PYTHON,
        network=network,
        argv=["python3", "-c", code],
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise RecensError(f"egress probe failed to run: {detail}")
    try:
        return json.loads(proc.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001
        raise RecensError("invalid egress probe output") from exc


def probe_http(
    podman: Podman, network: str, url: str, *, timeout: float = 3.0
) -> Tuple[bool, str]:
    code = (
        "import json,urllib.request\n"
        f"try:\n"
        f"    r=urllib.request.urlopen({url!r}, timeout={timeout})\n"
        f"    print(json.dumps({{'ok': True, 'status': r.status}}))\n"
        f"except Exception as e:\n"
        f"    print(json.dumps({{'ok': False, 'error': str(e)}}))\n"
    )
    proc = podman.run_oneshot(
        images.PYTHON,
        network=network,
        argv=["python3", "-c", code],
    )
    if proc.returncode != 0:
        return False, proc.stderr.decode("utf-8", "replace").strip()
    try:
        result = json.loads(proc.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return False, "invalid HTTP probe output"
    if result.get("ok"):
        return True, str(result.get("status"))
    return False, str(result.get("error"))


def wait_http(
    podman: Podman,
    network: str,
    url: str,
    *,
    timeout: float = 45.0,
) -> Tuple[bool, str]:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        ok, detail = probe_http(podman, network, url)
        if ok:
            return True, detail
        last = detail
        time.sleep(1.0)
    return False, last


def _http_server_args(port: int = 8080) -> List[str]:
    return [
        "python3",
        "-c",
        (
            "import http.server, socketserver\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            "socketserver.TCPServer.allow_reuse_address=True\n"
            f"socketserver.TCPServer(('0.0.0.0', {port}), H).serve_forever()\n"
        ),
    ]


def _with_labels(manifest: Dict[str, Any], kind: str, extra: Optional[Dict[str, str]] = None) -> List[str]:
    args: List[str] = []
    merged = labels(manifest, kind)
    merged.update(extra or {})
    for key, value in merged.items():
        args.extend(["--label", f"{key}={value}"])
    return args


def _create_server(
    manifest: Dict[str, Any],
    podman: Podman,
    name: str,
    network: str,
    *,
    internal: bool = True,
) -> str:
    args = [
        "run",
        "-d",
        "--name",
        name,
        "--network",
        network,
        "--pull=never",
        "--security-opt",
        "no-new-privileges",
        "--cap-drop=ALL",
    ]
    args.extend(_with_labels(manifest, "probe"))
    args.append(images.PYTHON)
    args.extend(_http_server_args())
    podman.run(args, timeout=60)
    item = podman.inspect("container", name) or {}
    return str(item.get("Id") or name)


def _cleanup(podman: Podman, containers: List[str], networks: List[str]) -> None:
    for name in containers:
        if name:
            podman.rm_container(name)
    for name in networks:
        if name:
            podman.network_rm(name)


def _direct_probe(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    lan_address: str,
    gateway: Optional[str],
) -> Tuple[bool, str]:
    token = secrets.token_hex(4)
    port = pick_port(paths, manifest, podman, lan_address, None, check_free=True)
    app_net = resource_name(manifest, f"probe-{token}-app")
    other_net = resource_name(manifest, f"probe-{token}-other")
    containers: List[str] = []
    networks: List[str] = []
    try:
        for net in (app_net, other_net):
            podman.network_create(net, internal=True, labels=_labels_map(manifest, "probe"))
            networks.append(net)
        app = _create_server(manifest, podman, f"recens-{token}-app", app_net)
        containers.append(f"recens-{token}-app")
        other = _create_server(manifest, podman, f"recens-{token}-other", other_net)
        containers.append(f"recens-{token}-other")
        # Publish loopback and the explicit LAN address.
        podman.run(
            [
                "run",
                "-d",
                "--name",
                f"recens-{token}-app-pub",
                "--network",
                app_net,
                "--pull=never",
                "--security-opt",
                "no-new-privileges",
                "--cap-drop=ALL",
                "-p",
                f"127.0.0.1:{port}:8080",
                "-p",
                f"{lan_address}:{port}:8080",
                *_with_labels(manifest, "probe"),
                images.PYTHON,
                *_http_server_args(),
            ],
            timeout=60,
        )
        containers.append(f"recens-{token}-app-pub")
        # The first server is kept only as the egress source; replace it with the
        # published one above. Remove the duplicate to avoid confusion.
        # (It is still a valid source on the app network.)
        time.sleep(0.7)
        ok_loop, loop_detail = host_http_ok(podman, f"http://127.0.0.1:{port}/", timeout=4)
        ok_lan, lan_detail = host_http_ok(podman, f"http://{lan_address}:{port}/", timeout=4)
        try:
            binds = assert_explicit_bindings(podman, port, lan_address)
            bind_error = ""
        except RecensError as exc:
            binds = []
            bind_error = str(exc)
        other_ip = podman.container_ip(other, other_net) or ""
        targets = {
            "internet_1": "1.1.1.1:443",
            "internet_2": "8.8.8.8:53",
            "host_lan": f"{lan_address}:{port}",
            "other_app": f"{other_ip}:8080",
        }
        if gateway:
            targets["gateway"] = f"{gateway}:80"
        egress = probe_egress(podman, app_net, targets)
        escaped = [name for name, item in egress.items() if item.get("connected")]
        if ok_loop and ok_lan and not bind_error and not escaped:
            return True, f"direct publication works; loopback={loop_detail} lan={lan_detail} bindings={binds}"
        reasons = []
        if not ok_loop:
            reasons.append(f"loopback failed: {loop_detail}")
        if not ok_lan:
            reasons.append(f"LAN failed: {lan_detail}")
        if bind_error:
            reasons.append(bind_error)
        if escaped:
            reasons.append(f"egress escaped to: {', '.join(sorted(escaped))}")
        return False, "; ".join(reasons)
    finally:
        _cleanup(podman, containers, networks)


def _labels_map(manifest: Dict[str, Any], kind: str) -> Dict[str, str]:
    return labels(manifest, kind)


def nginx_config(upstream_ip: str, upstream_port: int) -> str:
    return (
        "server {\n"
        "    listen 8080;\n"
        "    server_name _;\n"
        "    location / {\n"
        f"        proxy_pass http://{upstream_ip}:{upstream_port};\n"
        "        proxy_http_version 1.1;\n"
        "        proxy_set_header Host $host;\n"
        "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "        proxy_set_header X-Forwarded-Proto $scheme;\n"
        "    }\n"
        "}\n"
    )


def _ingress_probe(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    lan_address: str,
    gateway: Optional[str],
) -> Tuple[bool, str]:
    token = secrets.token_hex(4)
    port = pick_port(paths, manifest, podman, lan_address, None, check_free=True)
    app_net = resource_name(manifest, f"probe-{token}-app")
    edge_net = resource_name(manifest, f"probe-{token}-edge")
    containers: List[str] = []
    networks: List[str] = []
    try:
        podman.network_create(app_net, internal=True, labels=_labels_map(manifest, "probe"))
        networks.append(app_net)
        podman.network_create(edge_net, internal=False, labels=_labels_map(manifest, "probe"))
        networks.append(edge_net)
        app = _create_server(manifest, podman, f"recens-{token}-app", app_net)
        containers.append(f"recens-{token}-app")
        app_id = podman.inspect("container", app) or {}
        app_ip = podman.container_ip(app, app_net)
        if not app_ip:
            return False, "probe app has no IP on internal network"
        conf_path = paths.generated_dir / f"probe-nginx-{token}.conf"
        paths.generated_dir.mkdir(parents=True, exist_ok=True)
        conf_path.write_text(nginx_config(app_ip, 8080), encoding="utf-8")
        ingress_name = f"recens-{token}-ingress"
        args = [
            "--name",
            ingress_name,
            "--network",
            app_net,
            "--network",
            edge_net,
            "--pull=never",
            "--sysctl",
            "net.ipv4.ip_forward=0",
            "-p",
            f"127.0.0.1:{port}:8080",
            "-p",
            f"{lan_address}:{port}:8080",
            *_with_labels(manifest, "probe"),
            images.NGINX,
        ]
        podman.create_container(args)
        containers.append(ingress_name)
        podman.cp_to_container(str(conf_path), ingress_name, "/etc/nginx/conf.d/default.conf")
        podman.start_container(ingress_name)
        time.sleep(0.8)
        ok_loop, loop_detail = host_http_ok(podman, f"http://127.0.0.1:{port}/", timeout=4)
        ok_lan, lan_detail = host_http_ok(podman, f"http://{lan_address}:{port}/", timeout=4)
        try:
            binds = assert_explicit_bindings(podman, port, lan_address)
            bind_error = ""
        except RecensError as exc:
            binds = []
            bind_error = str(exc)
        targets = {
            "internet_1": "1.1.1.1:443",
            "internet_2": "8.8.8.8:53",
            "host_lan": f"{lan_address}:{port}",
        }
        if gateway:
            targets["gateway"] = f"{gateway}:80"
        egress = probe_egress(podman, app_net, targets)
        escaped = [name for name, item in egress.items() if item.get("connected")]
        # Check that the app cannot turn the ingress into a forward proxy.
        ingress_ip = podman.container_ip(ingress_name, app_net)
        forward_ok = True
        forward_detail = ""
        if ingress_ip:
            code = (
                "import socket\n"
                "s=socket.create_connection((%r, 8080), 2)\n"
                "s.sendall(b'CONNECT 1.1.1.1:443 HTTP/1.1\\r\\nHost: 1.1.1.1:443\\r\\n\\r\\n')\n"
                "data=s.recv(200).decode('latin1','replace')\n"
                "print(data.splitlines()[0] if data else '')\n"
            ) % ingress_ip
            proc = podman.exec_capture(app, ["python3", "-c", code], check=False)
            first = proc.stdout.decode("utf-8", "replace").strip().splitlines()
            line = first[0] if first else ""
            forward_detail = line
            if " 200 " in line or " 201 " in line:
                forward_ok = False
        if ok_loop and ok_lan and not bind_error and not escaped and forward_ok:
            return True, f"ingress fallback works; loopback={loop_detail} lan={lan_detail} bindings={binds} CONNECT={forward_detail}"
        reasons = []
        if not ok_loop:
            reasons.append(f"loopback failed: {loop_detail}")
        if not ok_lan:
            reasons.append(f"LAN failed: {lan_detail}")
        if bind_error:
            reasons.append(bind_error)
        if escaped:
            reasons.append(f"egress escaped to: {', '.join(sorted(escaped))}")
        if not forward_ok:
            reasons.append(f"ingress acted as forward proxy: {forward_detail}")
        return False, "; ".join(reasons)
    finally:
        _cleanup(podman, containers, networks)


def probe_capability(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    lan_address: str,
) -> Tuple[str, str]:
    gateway = host_default_gateway(podman)
    ok_direct, detail_direct = _direct_probe(paths, manifest, podman, lan_address, gateway)
    if ok_direct:
        return "direct", detail_direct
    ok_ingress, detail_ingress = _ingress_probe(paths, manifest, podman, lan_address, gateway)
    if ok_ingress:
        return "ingress", f"direct failed ({detail_direct}); ingress: {detail_ingress}"
    raise RecensError(
        f"neither direct publication nor ingress fallback satisfies M0; direct: {detail_direct}; ingress: {detail_ingress}"
    )


def create_ingress(
    paths: Paths,
    manifest: Dict[str, Any],
    podman: Podman,
    app: Dict[str, Any],
    testbox_id: str,
    testbox_ip: str,
    app_network: str,
    edge_network: str,
    lan_address: Optional[str],
    upstream_port: int,
) -> str:
    slug = app["slug"]
    name = resource_name(manifest, f"{slug}-ingress")
    if podman.exists("container", name):
        item = podman.inspect("container", name) or {}
        item_labels = (item.get("Config") or {}).get("Labels") or {}
        if item_labels.get("io.recens-dev.installation") != manifest.get("installation_id"):
            raise RecensError(f"container {name} exists but is not owned by this installation")
        podman.rm_container(name)
    port = int(app["port"])
    conf_path = paths.generated_dir / f"ingress-{slug}.conf"
    paths.generated_dir.mkdir(parents=True, exist_ok=True)
    conf_path.write_text(nginx_config(testbox_ip, int(upstream_port)), encoding="utf-8")
    args = [
        "--name",
        name,
        "--network",
        app_network,
        "--network",
        edge_network,
        "--pull=never",
        "--sysctl",
        "net.ipv4.ip_forward=0",
        "--security-opt",
        "no-new-privileges",
        "-p",
        f"127.0.0.1:{port}:8080",
    ]
    if app.get("lan_enabled") and lan_address:
        args.extend(["-p", f"{lan_address}:{port}:8080"])
    for key, value in labels(manifest, "ingress", slug=slug).items():
        args.extend(["--label", f"{key}={value}"])
    args.append(images.NGINX)
    podman.create_container(args)
    podman.cp_to_container(str(conf_path), name, "/etc/nginx/conf.d/default.conf")
    podman.start_container(name)
    item = podman.inspect("container", name) or {}
    return str(item.get("Id") or name)


def remove_ingress(manifest: Dict[str, Any], podman: Podman, app: Dict[str, Any]) -> None:
    name = resource_name(manifest, f"{app['slug']}-ingress")
    if podman.exists("container", name):
        podman.rm_container(name)
    item = app.get("resources", {}).get("ingress")
    if item and podman.exists("container", item.get("id", "")):
        podman.rm_container(item["id"])
