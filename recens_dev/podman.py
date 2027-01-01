from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Sequence

from . import providers
from .util import RecensError, run


class Podman:
    def __init__(self) -> None:
        override = os.environ.get("RECENS_PODMAN")
        if override:
            self.binary = override
        elif os.environ.get("RECENS_IN_DEVBOX") == "1":
            self.binary = shutil.which("podman-remote") or "podman-remote"
        elif os.environ.get("CONTAINER_HOST") and shutil.which("podman-remote"):
            self.binary = shutil.which("podman-remote") or "podman-remote"
        elif shutil.which("podman"):
            self.binary = "podman"
        elif shutil.which("podman-remote"):
            self.binary = "podman-remote"
        else:
            raise RecensError(
                "rootless Podman is required but no 'podman' or 'podman-remote' binary was found"
            )

    def _argv(self, args: Sequence[str]) -> List[str]:
        return [self.binary] + [str(a) for a in args]

    def run(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        capture: bool = True,
        input_data: Optional[bytes] = None,
        timeout: Optional[float] = None,
        env: Optional[Dict[str, str]] = None,
        allow_provider_env: bool = False,
    ) -> subprocess.CompletedProcess:
        return run(
            self._argv(args),
            check=check,
            capture=capture,
            input_data=input_data,
            timeout=timeout,
            env=env,
            allow_provider_env=allow_provider_env,
        )

    def info(self) -> Dict[str, Any]:
        proc = self.run(["info", "--format", "json"])
        try:
            data = json.loads(proc.stdout.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RecensError("could not parse 'podman info' output") from exc
        if not isinstance(data, dict):
            raise RecensError("unexpected 'podman info' output")
        return data

    def server_version(self) -> str:
        info = self.info()
        version = info.get("version") or {}
        return str(version.get("Version") or version.get("version") or "unknown")

    def rootless(self) -> bool:
        info = self.info()
        return bool(info.get("host", {}).get("security", {}).get("rootless"))

    def inspect(self, kind: str, ref: str) -> Optional[Dict[str, Any]]:
        proc = self.run([kind, "inspect", ref], check=False)
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
        if isinstance(data, list):
            return data[0] if data else None
        return data if isinstance(data, dict) else None

    def exists(self, kind: str, ref: str) -> bool:
        return self.inspect(kind, ref) is not None

    def image_id(self, ref: str) -> Optional[str]:
        item = self.inspect("image", ref)
        if not item:
            return None
        return str(item.get("Id") or item.get("ID") or "") or None

    def image_labels(self, ref: str) -> Dict[str, str]:
        item = self.inspect("image", ref) or {}
        return dict(item.get("Labels") or {})

    def container_running(self, ref: str) -> bool:
        item = self.inspect("container", ref)
        if not item:
            return False
        state = item.get("State") or {}
        return bool(state.get("Running")) or state.get("Status") == "running"

    def container_labels(self, ref: str) -> Dict[str, str]:
        item = self.inspect("container", ref) or {}
        return dict((item.get("Config") or {}).get("Labels") or {})

    def container_ip(self, ref: str, network: str) -> Optional[str]:
        item = self.inspect("container", ref)
        if not item:
            return None
        networks = ((item.get("NetworkSettings") or {}).get("Networks") or {})
        entry = networks.get(network)
        if isinstance(entry, dict):
            ipam = entry.get("IPAMConfig")
            ip = ipam.get("IPv4Address") if isinstance(ipam, dict) else None
            ip = ip or entry.get("IPAddress") or entry.get("ipv4_address")
            if ip:
                return str(ip).split("/", 1)[0]
        return None

    def ensure_image(self, ref: str) -> str:
        existing = self.image_id(ref)
        if existing:
            return existing
        self.run(["pull", ref], timeout=1800)
        image = self.image_id(ref)
        if not image:
            raise RecensError(f"pulled image not found: {ref}")
        return image

    def build(
        self,
        *,
        context: str,
        dockerfile: Optional[str],
        target: Optional[str],
        tag: str,
        labels: Dict[str, str],
        build_args: Optional[Dict[str, str]] = None,
        pull: str = "missing",
    ) -> str:
        args: List[str] = ["build", f"--pull={pull}", "-t", tag]
        if dockerfile:
            args.extend(["-f", dockerfile])
        if target:
            args.extend(["--target", target])
        for key, value in (build_args or {}).items():
            args.extend(["--build-arg", f"{key}={value}"])
        for key, value in labels.items():
            args.extend(["--label", f"{key}={value}"])
        args.append(context)
        self.run(args, timeout=3600)
        image = self.image_id(tag)
        if not image:
            raise RecensError(f"built image not found: {tag}")
        return image

    def network_create(self, name: str, *, internal: bool, labels: Dict[str, str]) -> str:
        args = ["network", "create"]
        if internal:
            args.append("--internal")
        for key, value in labels.items():
            args.extend(["--label", f"{key}={value}"])
        args.append(name)
        proc = self.run(args)
        text = proc.stdout.decode("utf-8").strip()
        if text:
            return text
        item = self.inspect("network", name) or {}
        return str(item.get("Id") or item.get("ID") or name)

    def network_connect(self, name: str, container: str) -> None:
        self.run(["network", "connect", name, container])

    def network_disconnect(self, name: str, container: str) -> None:
        self.run(["network", "disconnect", name, container], check=False)

    def network_rm(self, ref: str) -> None:
        self.run(["network", "rm", ref], check=False)

    def volume_create(self, name: str, labels: Dict[str, str]) -> str:
        args = ["volume", "create"]
        for key, value in labels.items():
            args.extend(["--label", f"{key}={value}"])
        args.append(name)
        proc = self.run(args)
        text = proc.stdout.decode("utf-8").strip()
        if text:
            return text
        item = self.inspect("volume", name) or {}
        return str(item.get("Name") or name)

    def volume_rm(self, ref: str) -> None:
        self.run(["volume", "rm", ref], check=False)

    def rm_container(self, ref: str, *, force: bool = True) -> None:
        args = ["rm"]
        if force:
            args.append("-f")
        args.append(ref)
        self.run(args, check=False)

    def stop_container(self, ref: str) -> None:
        self.run(["stop", ref], check=False)

    def start_container(self, ref: str) -> None:
        self.run(["start", ref])

    def create_container(self, args: Sequence[str]) -> str:
        proc = self.run(["create", *args])
        text = proc.stdout.decode("utf-8").strip()
        if text:
            return text
        for token in args:
            if token.startswith("--name="):
                name = token.split("=", 1)[1]
                item = self.inspect("container", name) or {}
                return str(item.get("Id") or "")
        return ""

    def cp_to_container(self, src: str, container: str, dest: str) -> None:
        self.run(["cp", src, f"{container}:{dest}"])

    def exec_capture(
        self,
        container: str,
        argv: Sequence[str],
        *,
        input_data: Optional[bytes] = None,
        check: bool = True,
        user: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        workdir: Optional[str] = None,
    ) -> subprocess.CompletedProcess:
        args: List[str] = ["exec"]
        if input_data is not None:
            args.append("-i")
        if user:
            args.extend(["--user", user])
        if workdir:
            args.extend(["--workdir", workdir])
        for key, value in (env or {}).items():
            args.extend(["-e", f"{key}={value}"])
        args.append(container)
        args.extend(argv)
        return self.run(args, check=check, input_data=input_data)

    def exec_text(self, container: str, argv: Sequence[str], **kwargs: Any) -> str:
        return self.exec_capture(container, argv, **kwargs).stdout.decode("utf-8", "replace")

    def exec_bytes(self, container: str, argv: Sequence[str], **kwargs: Any) -> bytes:
        return self.exec_capture(container, argv, **kwargs).stdout

    def logs(self, container: str, follow: bool = True) -> int:
        args = [self.binary, "logs"]
        if follow:
            args.append("-f")
        args.append(container)
        try:
            proc = run(args, capture=False, check=False, env=providers.sanitized_env())
            return proc.returncode
        except KeyboardInterrupt:
            return 130

    def run_oneshot(
        self,
        image: str,
        *,
        argv: Optional[Sequence[str]] = None,
        network: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        labels: Optional[Dict[str, str]] = None,
        entrypoint: Optional[str] = None,
        user: Optional[str] = None,
        extra: Optional[Sequence[str]] = None,
    ) -> subprocess.CompletedProcess:
        args: List[str] = ["run", "--rm", "--pull=never"]
        if network:
            args.extend(["--network", network])
        if entrypoint:
            args.extend(["--entrypoint", entrypoint])
        if user:
            args.extend(["--user", user])
        for key, value in (env or {}).items():
            args.extend(["--env", f"{key}={value}"])
        for key, value in (labels or {}).items():
            args.extend(["--label", f"{key}={value}"])
        args.extend(extra or [])
        args.append(image)
        args.extend(argv or [])
        return self.run(args, check=False, timeout=120)


def label_args(label_map: Dict[str, str]) -> List[str]:
    args: List[str] = []
    for key, value in label_map.items():
        args.extend(["--label", f"{key}={value}"])
    return args
