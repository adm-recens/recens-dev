from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import providers, redaction

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".cache"}
_MAX_FILE_BYTES = 5 * 1024 * 1024


def _patterns_for(values: Iterable[str]) -> List[Tuple[str, Any]]:
    checks: List[Tuple[str, Any]] = []
    for value in values:
        if isinstance(value, str) and len(value) >= 4:
            checks.append(("value", value))
    for pattern in redaction.SECRET_PATTERNS:
        checks.append(("pattern", pattern))
    return checks


def scan_text(text: str, values: Iterable[str]) -> bool:
    for kind, check in _patterns_for(values):
        if kind == "value":
            if check in text:
                return True
        elif check.search(text):
            return True
    return False


def scan_bytes(data: bytes, values: Iterable[str]) -> bool:
    try:
        text = data.decode("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return False
    return scan_text(text, values)


def scan_file(path: Path, values: Iterable[str]) -> bool:
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return False
        return scan_bytes(path.read_bytes(), values)
    except OSError:
        return False


def scan_tree(
    root: Path,
    values: Iterable[str],
    *,
    extra_files: Optional[Iterable[Path]] = None,
    skip_dirs: Optional[Iterable[str]] = None,
) -> List[str]:
    value_list = [value for value in values if isinstance(value, str) and value]
    checks = _patterns_for(value_list)
    if not checks:
        return []
    hits: List[str] = []
    seen = set()

    def check_file(path: Path, label: str) -> None:
        if label in seen:
            return
        seen.add(label)
        if scan_file(path, value_list):
            hits.append(label)

    if root.is_file():
        check_file(root, str(root))
        return hits
    skipped = set(SKIP_DIRS if skip_dirs is None else skip_dirs)
    if root.is_dir():
        for current, dirs, files in os.walk(str(root)):
            dirs[:] = sorted(d for d in dirs if d not in skipped)
            for name in sorted(files):
                path = Path(current) / name
                try:
                    label = path.relative_to(root).as_posix()
                except ValueError:
                    label = str(path)
                check_file(path, label)
    for path in extra_files or []:
        if path.is_file():
            try:
                label = path.relative_to(root).as_posix()
            except ValueError:
                label = str(path)
            check_file(path, label)
    return sorted(set(hits))


def present_values(environ: Optional[Dict[str, str]] = None) -> List[str]:
    return providers.present_values(environ)


def scan_for_provider_leaks(root: Path, environ: Optional[Dict[str, str]] = None) -> List[str]:
    return scan_tree(root, present_values(environ))


def descriptor_secret_paths(descriptor: Dict[str, Any], values: Iterable[str]) -> List[str]:
    hits: List[str] = []
    runtime = descriptor.get("runtime") or {}
    env = runtime.get("env") or {}
    if isinstance(env, dict):
        for key, value in env.items():
            if str(key) in providers.PROVIDER_ENV_VARS:
                hits.append(f"runtime.env.{key}")
            elif isinstance(value, str) and scan_text(value, values):
                hits.append(f"runtime.env.{key}")
    if scan_text(str(descriptor), values) and not hits:
        hits.append("recens.json")
    return hits


def check_build_context(
    context_path: Path,
    dockerfile_path: Path,
    descriptor: Dict[str, Any],
    environ: Optional[Dict[str, str]] = None,
) -> List[str]:
    values = present_values(environ)
    hits = scan_tree(
        context_path,
        values,
        extra_files=[dockerfile_path],
        skip_dirs={".git", "__pycache__"},
    )
    hits.extend(descriptor_secret_paths(descriptor, values))
    return sorted(set(hits))


def check_image_text(text: str, environ: Optional[Dict[str, str]] = None) -> bool:
    return scan_text(text, present_values(environ))


def format_leak_warning(slug_or_scope: str, paths: List[str]) -> str:
    shown = ", ".join(paths[:5])
    if len(paths) > 5:
        shown += f", ... ({len(paths)} files)"
    return (
        f"secret scan detected provider key material in {slug_or_scope}: {shown}. "
        "Remove it from source/history and rotate the key."
    )
