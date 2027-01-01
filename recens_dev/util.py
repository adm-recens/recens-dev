from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import eventlog, providers, redaction


class RecensError(Exception):
    """Expected, user-facing harness error."""


def fail(message: str, code: int = 1) -> None:
    raise RecensError(message)


def run(
    argv: Sequence[str],
    *,
    check: bool = True,
    capture: bool = True,
    input_data: Optional[bytes] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
    cwd: Optional[str] = None,
    allow_provider_env: bool = False,
) -> subprocess.CompletedProcess:
    child_env = providers.child_env(env, include_provider=allow_provider_env)
    started = time.monotonic()
    try:
        proc = subprocess.run(
            list(argv),
            input=input_data,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            env=child_env,
            timeout=timeout,
            cwd=cwd,
        )
    except FileNotFoundError as exc:
        elapsed = (time.monotonic() - started) * 1000.0
        message = f"command not found: {argv[0]}"
        eventlog.command_event(
            argv,
            returncode=-1,
            duration_ms=elapsed,
            error=message,
            input_bytes=len(input_data) if input_data is not None else None,
            captured=capture,
        )
        raise RecensError(message) from exc
    except subprocess.TimeoutExpired as exc:
        elapsed = (time.monotonic() - started) * 1000.0
        message = f"command timed out after {timeout}s: {shell_join(redaction.redact_argv(argv))}"
        eventlog.command_event(
            argv,
            returncode=-1,
            duration_ms=elapsed,
            error=message,
            input_bytes=len(input_data) if input_data is not None else None,
            captured=capture,
        )
        raise RecensError(message) from exc
    elapsed = (time.monotonic() - started) * 1000.0
    out = _decode(getattr(proc, "stdout", None))
    err = _decode(getattr(proc, "stderr", None))
    detail = redaction.redact_text((err or out or "").strip())
    if check and proc.returncode != 0:
        cmd = shell_join(redaction.redact_argv(argv))
        message = (
            f"command failed ({proc.returncode}): {cmd}"
            + (f"\n{detail}" if detail else "")
        )
        eventlog.command_event(
            argv,
            returncode=proc.returncode,
            duration_ms=elapsed,
            error=detail or message,
            input_bytes=len(input_data) if input_data is not None else None,
            captured=capture,
        )
        raise RecensError(message)
    eventlog.command_event(
        argv,
        returncode=proc.returncode,
        duration_ms=elapsed,
        error=detail if proc.returncode != 0 else None,
        input_bytes=len(input_data) if input_data is not None else None,
        captured=capture,
    )
    return proc


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def out(proc: subprocess.CompletedProcess) -> str:
    return _decode(proc.stdout)


def err(proc: subprocess.CompletedProcess) -> str:
    return _decode(proc.stderr)


def run_json(argv: Sequence[str], **kwargs: Any) -> Any:
    proc = run(argv, **kwargs)
    text = out(proc).strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RecensError(f"invalid JSON from {' '.join(argv[:2])}: {exc}") from exc


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except json.JSONDecodeError as exc:
        raise RecensError(f"invalid JSON in {path}: {exc}") from exc


def write_json_atomic(path: Path, value: Any, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    data = json.dumps(value, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode or 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(path))
        if mode is not None:
            os.chmod(str(path), mode)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def ensure_dir(path: Path, mode: int = 0o700) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path), mode)
    except OSError:
        pass


def is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def normalize_rel(path: Path, root: Path) -> Optional[str]:
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    text = rel.as_posix()
    return "" if text == "." else text


def shell_join(argv: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(a)) for a in argv)


def print_err(message: str) -> None:
    print(message, file=sys.stderr)


def mask_url(url: str) -> str:
    # Hide the password in postgresql://user:pass@host/db
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    if ":" in creds:
        user = creds.split(":", 1)[0]
        creds = f"{user}:***"
    return f"{scheme}://{creds}@{host}"
