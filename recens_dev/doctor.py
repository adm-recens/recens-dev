from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Dict, List, Tuple

from . import images, leakguard, providers
from .apps import DESCRIPTOR_NAME, load_descriptor
from .config import Paths, load_config
from .launcher import launcher_on_path, launcher_path
from .podman import Podman
from .session_helper import clipboard_available
from .state import load_manifest, load_secrets
from .util import RecensError


class Doctor:
    def __init__(self) -> None:
        self.items: List[Tuple[str, str, str]] = []

    def ok(self, message: str) -> None:
        self.items.append(("ok", "OK", message))

    def warn(self, message: str) -> None:
        self.items.append(("warn", "WARN", message))

    def fail(self, message: str) -> None:
        self.items.append(("fail", "FAIL", message))

    def has_failures(self) -> bool:
        return any(level == "fail" for level, _, _ in self.items)

    def render(self) -> str:
        lines = []
        for level, label, message in self.items:
            lines.append(f"[{label}] {message}")
        return "\n".join(lines)


def firewall_hint() -> str:
    if shutil.which("firewall-cmd"):
        return "firewall-cmd --permanent --add-port=<port>/tcp && firewall-cmd --reload"
    if shutil.which("ufw"):
        return "ufw allow <port>/tcp"
    if shutil.which("nft"):
        return "add a scoped nftables rule for the selected LAN address and port"
    return "no supported firewall tool detected; configure the host firewall manually"


def run_doctor(paths: Paths) -> Doctor:
    report = Doctor()
    try:
        config = load_config(paths)
    except RecensError as exc:
        report.fail(str(exc))
        config = {}
    if paths.config_file.exists():
        report.ok(f"config: {paths.config_file}")
    else:
        report.warn(f"config not created yet: {paths.config_file}")
    if config.get("lan_address"):
        report.ok(f"LAN address configured: {config['lan_address']}")
    else:
        report.warn("no LAN address configured; LAN exposure is unavailable")
    provider_labels = providers.present_labels()
    if provider_labels:
        report.ok(
            "provider keys in host environment: "
            + ", ".join(provider_labels)
            + " (values hidden)"
        )
    else:
        report.warn(
            "no provider API key in host environment; export OPENROUTER_API_KEY, "
            "MOONSHOT_API_KEY, or GEMINI_API_KEY before 'recens work' or 'recens open'"
        )

    launcher = launcher_path()
    if not paths.in_devbox:
        if launcher.is_symlink() or launcher.exists():
            report.ok(f"launcher present: {launcher}")
            if launcher_on_path():
                report.ok("launcher directory is on PATH")
            else:
                report.warn(
                    f"launcher directory {launcher.parent} is not on PATH; bare 'recens' may not work"
                )
        else:
            report.warn("launcher not installed; run 'recens up' to create it")
        if clipboard_available():
            report.ok("host clipboard tools available for paste")
        else:
            report.warn(
                "no host clipboard tool found (wl-paste/xclip/xsel); "
                "clipboard paste of images/files is unavailable"
            )

    try:
        podman = Podman()
        report.ok(f"Podman client: {podman.binary}")
        if podman.rootless():
            report.ok("Podman is running rootless")
        else:
            report.fail("Podman is not rootless")
        report.ok(f"Podman server version: {podman.server_version()}")
    except RecensError as exc:
        report.fail(f"Podman: {exc}")
        return report

    manifest = load_manifest(paths, required=False)
    if manifest is None:
        report.fail(f"no manifest at {paths.manifest_file}; run 'recens up'")
        return report
    try:
        secrets = load_secrets(paths)
        report.ok("secrets file present")
    except RecensError as exc:
        report.fail(str(exc))
        secrets = None
    try:
        mode = os.stat(str(paths.state_dir)).st_mode & 0o777
        if mode & 0o077 == 0:
            report.ok(f"state directory permissions: {oct(mode)}")
        else:
            report.warn(f"state directory permissions are broader than 0700: {oct(mode)}")
    except OSError:
        pass
    try:
        mode = os.stat(str(paths.secrets_file)).st_mode & 0o777
        if mode & 0o077 == 0:
            report.ok("secrets permissions: 0600")
        else:
            report.fail(f"secrets permissions are too broad: {oct(mode)}")
    except OSError:
        pass
    if paths.logs_dir.exists():
        try:
            mode = os.stat(str(paths.logs_dir)).st_mode & 0o777
            if mode & 0o077 == 0:
                report.ok(f"event log directory permissions: {oct(mode)}")
            else:
                report.warn(f"event log directory permissions are broader than 0700: {oct(mode)}")
        except OSError:
            pass
    if paths.log_file.exists():
        try:
            mode = os.stat(str(paths.log_file)).st_mode & 0o777
            if mode & 0o077 == 0:
                report.ok("event log permissions: 0600")
            else:
                report.warn(f"event log permissions are broader than 0600: {oct(mode)}")
        except OSError:
            pass

    capability = manifest.get("capability") or {}
    if capability.get("mode") in ("direct", "ingress"):
        report.ok(f"network capability: {capability.get('mode')}")
    else:
        report.fail("network capability has not been probed; run 'recens up'")

    for ref in images.REQUIRED_IMAGES:
        if podman.image_id(ref):
            report.ok(f"image present: {ref}")
        else:
            report.fail(f"image missing: {ref}")
    dev_image = manifest.get("core", {}).get("images", {}).get("devbox") or {}
    dev_image_id = dev_image.get("id")
    if dev_image_id and podman.image_id(dev_image_id):
        report.ok(f"devbox image present: {dev_image.get('name', dev_image_id)}")
    else:
        report.fail("devbox image is missing")
    devbox_id = manifest.get("core", {}).get("containers", {}).get("devbox", {}).get("id")
    if devbox_id and podman.container_running(devbox_id):
        report.ok("devbox container is running")
        item = podman.inspect("container", devbox_id) or {}
        mounts = item.get("Mounts") or []
        destinations = {str(m.get("Destination")) for m in mounts if isinstance(m, dict)}
        if "/projects" in destinations:
            report.ok("devbox mounts /projects")
        else:
            report.fail("devbox does not mount /projects")
        if "/run/podman/podman.sock" in destinations:
            report.ok("devbox has the rootless Podman socket")
        else:
            report.fail("devbox does not mount the Podman socket")
        if "/attachments" in destinations:
            report.ok("devbox mounts read-only /attachments")
        else:
            report.warn("devbox does not mount /attachments; clipboard file import is unavailable")
        if "/home/devbox" in destinations:
            report.warn("devbox mounts the entire home directory; state should be limited to opencode subdirectories")
        else:
            report.ok("devbox does not mount a broad home volume")
        host_config = item.get("HostConfig") or {}
        if host_config.get("ReadonlyRootfs"):
            report.ok("devbox root filesystem is read-only")
        else:
            report.warn("devbox root filesystem is writable; recreate it with 'recens up'")
        devbox_env = ((item.get("Config") or {}).get("Env") or [])
        if providers.provider_env_names_in_values([str(v) for v in devbox_env]):
            report.fail("devbox container contains provider keys; run 'recens up' to recreate it")
        else:
            report.ok("devbox container has no provider keys")
    else:
        report.fail("devbox container is not running")
    pg_id = manifest.get("core", {}).get("containers", {}).get("postgres", {}).get("id")
    if pg_id and podman.container_running(pg_id):
        report.ok("PostgreSQL container is running")
    else:
        report.fail("PostgreSQL container is not running")
    for key, name in (("devbox", "devbox network"), ("edge", "edge network")):
        item = manifest.get("core", {}).get("networks", {}).get(key)
        if item and podman.exists("network", item.get("id", "")):
            report.ok(f"{name} present")
        else:
            report.fail(f"{name} missing")

    hint = firewall_hint()
    for slug, app in manifest.get("apps", {}).items():
        path = paths.project_path(app["path"])
        if path.is_dir():
            report.ok(f"{slug}: project path exists")
            leaks = leakguard.scan_for_provider_leaks(path)
            if leaks:
                report.warn(leakguard.format_leak_warning(f"project '{slug}'", leaks))
            else:
                report.ok(f"{slug}: no provider key material detected in project files")
        else:
            report.fail(f"{slug}: project path missing: {path}")
        try:
            if path.is_dir():
                descriptor = load_descriptor(paths, path)
                if descriptor["slug"] != slug:
                    report.fail(f"{slug}: descriptor slug mismatch")
                else:
                    report.ok(f"{slug}: descriptor valid")
        except RecensError as exc:
            report.fail(f"{slug}: {exc}")
        current = app.get("current_iteration")
        if current:
            record = app.get("iterations", {}).get(current)
            if not record:
                report.fail(f"{slug}: current iteration {current} is not recorded")
            elif not podman.image_id(record.get("image_id", "")):
                report.fail(f"{slug}: current image is missing")
            else:
                report.ok(f"{slug}: current iteration {current}")
        else:
            report.warn(f"{slug}: not deployed yet")
        testbox = app.get("resources", {}).get("testbox")
        if testbox and podman.exists("container", testbox.get("id", "")):
            if podman.container_running(testbox["id"]):
                report.ok(f"{slug}: testbox running")
                item = podman.inspect("container", testbox["id"]) or {}
                mounts = item.get("Mounts") or []
                dests = {str(m.get("Destination")) for m in mounts if isinstance(m, dict)}
                if "/projects" in dests:
                    report.fail(f"{slug}: testbox has a project mount")
                else:
                    report.ok(f"{slug}: testbox has no project mount")
                if "/run/podman/podman.sock" in dests:
                    report.fail(f"{slug}: testbox has a Podman socket")
                if app.get("lan_enabled"):
                    report.ok(f"{slug}: LAN port {app.get('port')} (rule: {hint})")
            else:
                report.warn(f"{slug}: testbox is not running")
        else:
            report.warn(f"{slug}: no testbox container")
        if app.get("pending"):
            report.fail(f"{slug}: unfinished deployment pending recovery")
    return report
