from __future__ import annotations

import os
from pathlib import Path

from . import eventlog
from .util import RecensError, ensure_dir


LAUNCHER_UNCHANGED = 0
LAUNCHER_CREATED = 1
LAUNCHER_FOREIGN = 2


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def launcher_dir() -> Path:
    override = os.environ.get("RECENS_LAUNCHER_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "bin"


def launcher_path() -> Path:
    return launcher_dir() / "recens"


def launcher_on_path() -> bool:
    target = launcher_dir()
    try:
        target_resolved = target.resolve()
    except OSError:
        return False
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).resolve() == target_resolved:
                return True
        except OSError:
            continue
    return False


def _link_points_to(link: Path, target: Path) -> bool:
    try:
        return link.resolve() == target.resolve()
    except (OSError, RuntimeError):
        return False


def ensure_launcher() -> int:
    bin_dir = launcher_dir()
    link = launcher_path()
    target = repo_root() / "recens"
    on_path = launcher_on_path()

    if not target.is_file():
        raise RecensError(f"launcher target is missing: {target}")

    ensure_dir(bin_dir, mode=0o755)

    if link.exists() or link.is_symlink():
        if link.is_symlink() and _link_points_to(link, target):
            eventlog.emit(
                "launcher",
                message="launcher already installed",
                data={"path": str(link), "target": str(target), "on_path": on_path},
            )
            return LAUNCHER_UNCHANGED
        eventlog.emit(
            "launcher",
            message="launcher path exists and is not owned by this harness; leaving unchanged",
            data={"path": str(link), "target": str(target), "on_path": on_path},
        )
        return LAUNCHER_FOREIGN

    try:
        link.symlink_to(str(target.resolve()))
    except OSError as exc:
        raise RecensError(
            f"could not create launcher symlink {link} -> {target}: {exc}"
        ) from exc

    eventlog.emit(
        "launcher",
        message="launcher created",
        data={"path": str(link), "target": str(target), "on_path": on_path},
    )
    return LAUNCHER_CREATED
