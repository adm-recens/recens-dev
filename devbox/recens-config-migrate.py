#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

RULES_PATH = "/opt/opencode/harness-rules.md"
OLD_DEFAULT_MODEL = "openrouter/deepseek/deepseek-v4-pro"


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
