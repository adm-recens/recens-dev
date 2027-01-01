#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

RULES_PATH = "/opt/opencode/harness-rules.md"
OLD_DEFAULT_MODEL = "openrouter/deepseek/deepseek-v4-pro"
MANAGED_PLUGINS = [
    "/opt/opencode/plugins/caveman.js",
    "/opt/opencode/plugins/graphify.js",
    "/opt/opencode/node_modules/superpowers",
    "/opt/opencode/plugins/harness-approval.js",
]
MANAGED_SKILLS = [
    "/opt/opencode/skills/engineering",
    "/opt/opencode/skills/ponytail",
    "/opt/opencode/skills/ui",
    "/opt/opencode/node_modules/superpowers/skills",
]
ALLOWED_BASH_COMMANDS = [
    "git status", "git diff", "git log", "git show",
    "git rev-parse", "git rev-list", "git describe", "git shortlog",
    "git blame", "git grep", "git ls-files", "git ls-tree",
    "git stash list", "git stash show",
    "ls", "pwd", "rg", "grep", "cat", "head", "tail", "wc",
    "stat", "file", "realpath", "readlink", "dirname", "basename",
    "which", "whereis", "type", "id", "whoami", "uname", "date",
    "echo", "printf", "tr", "cut", "od", "hexdump", "column", "nl",
    "sha256sum", "sha1sum", "md5sum", "diff", "cmp", "comm",
]


def _managed_permission() -> Dict[str, Any]:
    bash: Dict[str, str] = {"*": "ask"}
    for command in ALLOWED_BASH_COMMANDS:
        bash[command] = "allow"
        bash[command + " *"] = "allow"
    return {
        "edit": {"*": "ask"},
        "bash": bash,
        "external_directory": {"*": "deny", "/projects/**": "allow"},
        "webfetch": "ask",
        "websearch": "ask",
        "question": "allow",
        "todowrite": "allow",
    }


MANAGED_PERMISSION = _managed_permission()


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, str):
        return [value]
    return []


def _merge_unique(existing: Any, managed: list) -> tuple:
    items = _as_list(existing)
    changed = False
    for entry in managed:
        if entry not in items:
            items.append(entry)
            changed = True
    return items, changed


def _normalize_plugin(config: Dict[str, Any]) -> bool:
    changed = False
    base = _as_list(config.get("plugin"))
    if "plugins" in config:
        legacy = config.pop("plugins")
        for item in _as_list(legacy):
            if item not in base:
                base.append(item)
        changed = True
    merged, _merged_changed = _merge_unique(base, MANAGED_PLUGINS)
    if config.get("plugin") != merged:
        config["plugin"] = merged
        changed = True
    return changed

def _normalize_skills(config: Dict[str, Any]) -> bool:
    value = config.get("skills")
    managed = list(MANAGED_SKILLS)
    if isinstance(value, dict):
        paths, changed = _merge_unique(value.get("paths"), managed)
        if changed:
            updated = dict(value)
            updated["paths"] = paths
            config["skills"] = updated
        return changed
    if isinstance(value, list) or value is None or isinstance(value, str):
        merged, changed = _merge_unique(value, managed)
        if changed or value is None:
            if config.get("skills") != merged:
                config["skills"] = merged
                return True
        return False
    config["skills"] = managed
    return True


def _normalize_permissions(config: Dict[str, Any]) -> bool:
    if config.get("permission") == MANAGED_PERMISSION:
        return False
    config["permission"] = json.loads(json.dumps(MANAGED_PERMISSION))
    return True


def migrate(user_path: Path, seed_path: Path) -> None:
    if not user_path.exists():
        user_path.parent.mkdir(parents=True, exist_ok=True)
        user_path.write_bytes(seed_path.read_bytes())
        return
    try:
        config: Any = json.loads(user_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(config, dict):
        return
    changed = False
    if not config.get("default_agent"):
        config["default_agent"] = "plan"
        changed = True
    instructions = config.get("instructions")
    if instructions is None:
        config["instructions"] = [RULES_PATH]
        changed = True
    elif isinstance(instructions, str):
        if instructions != RULES_PATH:
            config["instructions"] = [instructions, RULES_PATH]
            changed = True
    elif isinstance(instructions, list):
        if RULES_PATH not in instructions:
            config["instructions"] = [*instructions, RULES_PATH]
            changed = True
    else:
        config["instructions"] = [RULES_PATH]
        changed = True
    if config.get("model") == OLD_DEFAULT_MODEL:
        config.pop("model", None)
        changed = True
    if _normalize_plugin(config):
        changed = True
    if _normalize_skills(config):
        changed = True
    if _normalize_permissions(config):
        changed = True
    if not changed:
        return
    try:
        mode = user_path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    tmp = user_path.with_name(f".{user_path.name}.tmp.{os.getpid()}")
    data = json.dumps(config, indent=2) + "\n"
    try:
        tmp.write_text(data, encoding="utf-8")
        os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(user_path))
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def main() -> int:
    if len(sys.argv) != 3:
        return 2
    user_path = Path(sys.argv[1])
    seed_path = Path(sys.argv[2])
    try:
        migrate(user_path, seed_path)
    except Exception as exc:  # noqa: BLE001
        print(f"recens: could not migrate opencode config: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
