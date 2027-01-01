from __future__ import annotations

import os
import re
import threading
from typing import Any, Dict, Iterable, List, Optional

from . import providers

_LOCK = threading.Lock()
_SECRET_VALUES = set()

SECRET_PATTERNS = (
    re.compile(r"\bsk-or-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
)

_URL_CREDENTIALS_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<user>[^:/@\s]+):(?P<password>[^@\s]+)@"
)
_ENV_VALUE_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>.*)$")
_SENSITIVE_KEY_HINTS = (
    "PASSWORD",
    "SECRET",
    "TOKEN",
    "API_KEY",
    "DATABASE_URL",
    "ACCESS_KEY",
    "PRIVATE_KEY",
)


def register_secret(value: Any) -> None:
    if not isinstance(value, str):
        return
    if len(value) < 4:
        return
    with _LOCK:
        _SECRET_VALUES.add(value)


def register_values(values: Iterable[Any]) -> None:
    for value in values:
        register_secret(value)


def _dynamic_values() -> List[str]:
    return providers.present_values()


def _all_values() -> List[str]:
    values = set(_dynamic_values())
    with _LOCK:
        values.update(_SECRET_VALUES)
    return sorted(values, key=len, reverse=True)


def redact_text(value: Any) -> str:
    text = "" if value is None else str(value)
    for secret in _all_values():
        if secret in text:
            text = text.replace(secret, "***")
    text = _URL_CREDENTIALS_RE.sub(r"\g<scheme>\g<user>:***@", text)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("***", text)
    return text


def _is_sensitive_env_key(key: str) -> bool:
    upper = key.upper()
    if upper in providers.PROVIDER_ENV_VARS:
        return True
    return any(hint in upper for hint in _SENSITIVE_KEY_HINTS)


def safe_env_entry(entry: str) -> str:
    match = _ENV_VALUE_RE.match(entry)
    if not match:
        return redact_text(entry)
    key = match.group("key")
    if _is_sensitive_env_key(key):
        return f"{key}=***"
    return redact_text(entry)


def redact_argv(argv: Iterable[Any]) -> List[str]:
    items = [str(item) for item in argv]
    result: List[str] = []
    for index, item in enumerate(items):
        previous = items[index - 1] if index > 0 else ""
        if previous in ("--env", "-e", "--build-arg", "--label") and "=" in item:
            result.append(safe_env_entry(item))
        elif item.startswith("--env=") or item.startswith("-e="):
            prefix, value = item.split("=", 1)
            result.append(f"{prefix}={safe_env_entry(value)}")
        else:
            result.append(redact_text(item))
    return result


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if any(hint in key_text.upper() for hint in ("PASSWORD", "SECRET", "TOKEN", "API_KEY")):
                result[key_text] = "***"
            else:
                result[key_text] = redact_value(item)
        return result
    return value


def register_secret_tree(value: Any) -> None:
    if isinstance(value, str):
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and any(
                hint in str(key).upper() for hint in ("PASSWORD", "SECRET", "TOKEN", "API_KEY")
            ):
                register_secret(item)
            else:
                register_secret_tree(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            register_secret_tree(item)

