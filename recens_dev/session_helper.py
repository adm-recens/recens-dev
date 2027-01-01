from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

from . import eventlog, providers
from .state import short_install
from .util import RecensError, ensure_dir


MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_FILES = 10
CLIPBOARD_TOOLS = ("wl-paste", "xclip", "xsel")
ATTACHMENTS_CONTAINER_DIR = "/attachments"


def sessions_root(paths, manifest: Dict[str, Any]) -> Path:
    override = os.environ.get("RECENS_SESSION_ROOT")
    if override:
        return Path(override).expanduser()
    recorded = (manifest.get("core") or {}).get("session_root")
    if recorded:
        return Path(str(recorded))
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    base = Path(runtime)
    if not base.is_dir():
        base = Path(tempfile.gettempdir()) / f"recens-dev-{os.getuid()}"
    return base / "recens-dev" / short_install(manifest) / "sessions"


def _which(name: str) -> Optional[str]:
    return shutil.which(name)


def clipboard_available() -> bool:
    return any(_which(tool) for tool in CLIPBOARD_TOOLS)


def _parse_uri_list(text: str) -> List[str]:
    paths: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("file://"):
            try:
                parsed = urlparse(line)
                if parsed.path:
                    paths.append(unquote(parsed.path))
            except ValueError:
                continue
    return paths


def _parse_gnome_copied(text: str) -> List[str]:
    paths: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("file://"):
            try:
                parsed = urlparse(line)
                if parsed.path:
                    paths.append(unquote(parsed.path))
            except ValueError:
                continue
    return paths


def _text_paths(text: str) -> List[str]:
    stripped = text.strip()
    if not stripped:
        return []
    paths = _parse_uri_list(stripped)
    if paths:
        return paths
    if "\n" in stripped:
        return []
    candidate = stripped
    if candidate.startswith("file://"):
        parsed = urlparse(candidate)
        if parsed.path:
            return [unquote(parsed.path)]
        return []
    if candidate.startswith("~") or candidate.startswith("/"):
        expanded = Path(candidate).expanduser()
        if expanded.exists():
            return [str(expanded)]
    return []


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    cleaned = cleaned.lstrip(".")
    if not cleaned:
        cleaned = "file"
    return cleaned[:120]


def import_files(
    source_paths: List[str],
    inbox: Path,
    session_id: str,
    *,
    max_bytes: int = MAX_FILE_BYTES,
    max_files: int = MAX_FILES,
) -> List[str]:
    ensure_dir(inbox, mode=0o700)
    imported: List[str] = []
    for source in source_paths[:max_files]:
        src = Path(source).expanduser()
        try:
            if src.is_symlink() or not src.is_file():
                continue
            size = src.stat().st_size
        except OSError:
            continue
        if size <= 0:
            continue
        if size > max_bytes:
            eventlog.emit(
                "clipboard",
                message="clipboard file skipped: exceeds size limit",
                data={"size": size, "limit": max_bytes},
            )
            continue
        name = sanitize_filename(src.name)
        dest = inbox / name
        counter = 1
        while dest.exists():
            stem = Path(name).stem
            suffix = Path(name).suffix
            dest = inbox / f"{stem}-{counter}{suffix}"
            counter += 1
        try:
            shutil.copy2(str(src), str(dest))
            os.chmod(str(dest), 0o444)
        except OSError:
            try:
                dest.unlink()
            except OSError:
                pass
            continue
        imported.append(f"{ATTACHMENTS_CONTAINER_DIR}/{session_id}/inbox/{dest.name}")
    return imported


class HostClipboard:
    def __init__(self) -> None:
        self._env = providers.sanitized_env()

    def available(self) -> bool:
        return clipboard_available()

    def _run(self, argv: List[str]) -> Optional[bytes]:
        if not _which(argv[0]):
            return None
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                timeout=5,
                env=self._env,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout

    def read_text(self) -> Optional[str]:
        if os.environ.get("WAYLAND_DISPLAY") and _which("wl-paste"):
            data = self._run(["wl-paste", "--no-newline"])
            if data is None:
                data = self._run(["wl-paste"])
            if data is not None:
                return data.decode("utf-8", errors="replace")
        if _which("xclip"):
            data = self._run(["xclip", "-selection", "clipboard", "-o"])
            if data is not None:
                return data.decode("utf-8", errors="replace")
        if _which("xsel"):
            data = self._run(["xsel", "--clipboard", "--output"])
            if data is not None:
                return data.decode("utf-8", errors="replace")
        return None

    def read_target(self, mime: str) -> Optional[bytes]:
        if os.environ.get("WAYLAND_DISPLAY") and _which("wl-paste"):
            data = self._run(["wl-paste", "-t", mime])
            if data:
                return data
        if _which("xclip"):
            data = self._run(["xclip", "-selection", "clipboard", "-t", mime, "-o"])
            if data:
                return data
        return None


class SessionHelper:
    def __init__(
        self,
        paths,
        manifest: Dict[str, Any],
        reader: Optional[HostClipboard] = None,
    ) -> None:
        self.paths = paths
        self.manifest = manifest
        self.reader = reader or HostClipboard()
        self.session_id = uuid.uuid4().hex[:12]
        self.root = sessions_root(paths, manifest)
        self.session_dir = self.root / self.session_id
        self.inbox = self.session_dir / "inbox"
        self.run_dir = paths.state_dir / "run"
        self.socket_path = self.run_dir / f"clipboard-{self.session_id}.sock"
        self._server: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def start(self) -> None:
        ensure_dir(self.root, mode=0o700)
        ensure_dir(self.session_dir, mode=0o700)
        ensure_dir(self.inbox, mode=0o700)
        ensure_dir(self.run_dir, mode=0o700)
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass
        try:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(self.socket_path))
            os.chmod(str(self.socket_path), 0o600)
            server.listen(5)
            server.settimeout(0.5)
        except OSError as exc:
            try:
                server.close()
            except Exception:
                pass
            raise RecensError(f"could not start clipboard session helper: {exc}") from exc
        self._server = server
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        eventlog.emit(
            "clipboard",
            message="clipboard session helper started",
            data={
                "session_id": self.session_id,
                "available": self.reader.available(),
            },
        )

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        self.cleanup()

    def cleanup(self) -> None:
        try:
            if self.socket_path.exists():
                self.socket_path.unlink()
        except OSError:
            pass
        try:
            if self.session_dir.exists():
                shutil.rmtree(str(self.session_dir))
        except OSError:
            pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            assert self._server is not None
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._handle_client(conn)

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            data = b""
            while b"\n" not in data and len(data) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.split(b"\n", 1)[0]
            try:
                request = json.loads(line.decode("utf-8")) if line else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                request = {}
            response = self.handle_request(request)
            payload = json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
            conn.sendall(payload)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def handle_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        op = request.get("op")
        if op == "text":
            text = self._text_for_paste()
            if text is None:
                return {"ok": False}
            return {"ok": True, "text": text}
        if op == "image":
            mime = str(request.get("mime") or "image/png")
            if not mime.startswith("image/"):
                return {"ok": False, "error": "unsupported mime"}
            data = self.reader.read_target(mime)
            if not data:
                return {"ok": False}
            return {
                "ok": True,
                "mime": mime,
                "data": base64.b64encode(data).decode("ascii"),
            }
        return {"ok": False, "error": "unsupported operation"}

    def _clipboard_file_list(self) -> List[str]:
        for target in ("text/uri-list", "x-special/gnome-copied-files"):
            data = self.reader.read_target(target)
            if not data:
                continue
            text = data.decode("utf-8", errors="replace")
            if target == "x-special/gnome-copied-files":
                paths = _parse_gnome_copied(text)
            else:
                paths = _parse_uri_list(text)
            if paths:
                return paths
        return []

    def _text_for_paste(self) -> Optional[str]:
        file_paths = self._clipboard_file_list()
        if not file_paths:
            text = self.reader.read_text()
            if text is None:
                return None
            file_paths = _text_paths(text)
            if not file_paths:
                return text
        imported = import_files(file_paths, self.inbox, self.session_id)
        if not imported:
            return ""
        return "\n".join(imported)


def init_session(paths, manifest: Dict[str, Any]) -> Optional[SessionHelper]:
    if paths.in_devbox:
        return None
    return SessionHelper(paths, manifest)
