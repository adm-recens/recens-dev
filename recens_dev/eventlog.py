from __future__ import annotations

import fcntl
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import redaction

SCHEMA = 1
MAX_BYTES = 2 * 1024 * 1024
KEEP_BACKUPS = 3
MAX_MESSAGE = 4000
MAX_DETAIL = 4000

_CURRENT: Optional["EventLog"] = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class EventLog:
    def __init__(self, paths: Any, command: str, argv: Iterable[Any]) -> None:
        self.paths = paths
        self.command = command
        self.run_id = uuid.uuid4().hex
        self.started = time.monotonic()
        self.app: Optional[str] = None
        self.pending: List[Dict[str, Any]] = []
        self.disabled = False
        self.warned = False
        self.seq = 0
        self.emit(
            "cli.start",
            data={"argv": redaction.redact_argv(argv)},
        )

    def set_app(self, app: Optional[str]) -> None:
        if app:
            self.app = str(app)

    def _record(
        self,
        event: str,
        *,
        level: str = "info",
        message: Optional[str] = None,
        app: Optional[str] = None,
        iteration: Optional[str] = None,
        status: Optional[str] = None,
        duration_ms: Optional[float] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.seq += 1
        record: Dict[str, Any] = {
            "schema": SCHEMA,
            "ts": now_iso(),
            "run_id": self.run_id,
            "seq": self.seq,
            "event": event,
            "level": level,
            "command": self.command,
        }
        target_app = app or self.app
        if target_app:
            record["app"] = str(target_app)
        if iteration:
            record["iteration"] = str(iteration)
        if status:
            record["status"] = status
        if duration_ms is not None:
            record["duration_ms"] = round(float(duration_ms), 1)
        if message:
            record["message"] = redaction.redact_text(str(message))[:MAX_MESSAGE]
        if data:
            record["data"] = redaction.redact_value(data)
        return record

    def _warn_once(self, exc: Exception) -> None:
        if self.warned:
            return
        self.warned = True
        try:
            print(f"recens: warning: event log unavailable: {redaction.redact_text(exc)}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass

    def _can_write(self) -> bool:
        try:
            return self.paths.state_dir.is_dir()
        except OSError:
            return False

    def _ensure_log_dir(self) -> Path:
        path = self.paths.logs_dir
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(str(path), 0o700)
        except OSError:
            pass
        return path

    def _rotate(self, log_path: Path, incoming: int) -> None:
        try:
            size = log_path.stat().st_size
        except OSError:
            size = 0
        if size + incoming <= MAX_BYTES:
            return
        for index in range(KEEP_BACKUPS, 0, -1):
            if index == 1:
                src = log_path
            else:
                src = log_path.with_name(f"{log_path.name}.{index - 1}")
            dst = log_path.with_name(f"{log_path.name}.{index}")
            if not src.exists():
                continue
            if dst.exists():
                try:
                    dst.unlink()
                except OSError:
                    pass
            os.replace(str(src), str(dst))

    def _append(self, records: List[Dict[str, Any]]) -> None:
        if not records:
            return
        log_dir = self._ensure_log_dir()
        log_path = self.paths.log_file
        lock_path = log_dir / ".events.lock"
        payload = b"".join(
            (json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8")
            for record in records
        )
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            self._rotate(log_path, len(payload))
            fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, payload)
            finally:
                os.close(fd)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def emit(
        self,
        event: str,
        *,
        level: str = "info",
        message: Optional[str] = None,
        app: Optional[str] = None,
        iteration: Optional[str] = None,
        status: Optional[str] = None,
        duration_ms: Optional[float] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        if self.disabled:
            return
        record = self._record(
            event,
            level=level,
            message=message,
            app=app,
            iteration=iteration,
            status=status,
            duration_ms=duration_ms,
            data=data,
        )
        try:
            if not self._can_write():
                self.pending.append(record)
                if len(self.pending) > 200:
                    self.pending = self.pending[-200:]
                return
            records = self.pending + [record]
            self.pending = []
            self._append(records)
        except Exception as exc:  # noqa: BLE001
            self._warn_once(exc)

    def finish(self, status: str, exit_code: int, error: Optional[str] = None) -> None:
        self.emit(
            "cli.finish",
            level="error" if status != "ok" else "info",
            status=status,
            message=error,
            duration_ms=(time.monotonic() - self.started) * 1000.0,
            data={"exit_code": int(exit_code)},
        )

    def disable(self) -> None:
        self.disabled = True
        self.pending = []


def configure(paths: Any, command: str, argv: Iterable[Any], app: Optional[str] = None) -> EventLog:
    global _CURRENT
    log = EventLog(paths, command, argv)
    if app:
        log.set_app(app)
    _CURRENT = log
    return log


def current() -> Optional[EventLog]:
    return _CURRENT


def emit(event: str, **fields: Any) -> None:
    log = _CURRENT
    if log is not None:
        log.emit(event, **fields)


def command_event(
    argv: Iterable[Any],
    *,
    returncode: int,
    duration_ms: float,
    error: Optional[str] = None,
    input_bytes: Optional[int] = None,
    captured: bool = True,
) -> None:
    log = _CURRENT
    if log is None or log.disabled:
        return
    data: Dict[str, Any] = {
        "argv": redaction.redact_argv(argv),
        "exit_code": int(returncode),
        "captured": bool(captured),
    }
    if input_bytes is not None:
        data["input_bytes"] = int(input_bytes)
    if error:
        error = redaction.redact_text(error)[:MAX_DETAIL]
    log.emit(
        "command",
        level="error" if returncode != 0 else "info",
        status="failed" if returncode != 0 else "ok",
        duration_ms=duration_ms,
        message=error,
        data=data,
    )


def disable() -> None:
    if _CURRENT is not None:
        _CURRENT.disable()


def log_files(paths: Any) -> List[Path]:
    log_dir = paths.logs_dir
    log_path = paths.log_file
    files: List[Path] = []
    for index in range(KEEP_BACKUPS, 0, -1):
        candidate = log_path.with_name(f"{log_path.name}.{index}")
        if candidate.exists():
            files.append(candidate)
    if log_path.exists():
        files.append(log_path)
    return files


def read_events(paths: Any, *, limit: int = 50, app: Optional[str] = None) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for path in log_files(paths):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            if app and record.get("app") != app:
                continue
            records.append(record)
    if limit and limit > 0:
        records = records[-limit:]
    return records


def format_event(record: Dict[str, Any]) -> str:
    ts = str(record.get("ts") or "-")
    level = str(record.get("level") or "info").upper()
    command = str(record.get("command") or "-")
    event = str(record.get("event") or "-")
    status = str(record.get("status") or "")
    message = redaction.redact_text(record.get("message") or "")
    duration = record.get("duration_ms")
    parts = [ts, f"{level:<5}", command, event]
    if status:
        parts.append(f"[{status}]")
    if duration is not None:
        parts.append(f"({duration}ms)")
    line = " ".join(parts)
    if message:
        line += f": {message}"
    data = record.get("data") or {}
    if event == "command" and isinstance(data, dict):
        argv = data.get("argv")
        if argv:
            line += f" :: {' '.join(str(x) for x in argv)}"
    return line
