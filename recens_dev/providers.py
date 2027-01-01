from __future__ import annotations

import os
from typing import Dict, List, Mapping, Optional

PROVIDER_ENV_VARS = (
    "OPENROUTER_API_KEY",
    "MOONSHOT_API_KEY",
    "GEMINI_API_KEY",
)

PROVIDER_LABELS = {
    "OPENROUTER_API_KEY": "OpenRouter",
    "MOONSHOT_API_KEY": "Moonshot",
    "GEMINI_API_KEY": "Google Gemini",
}

PROVIDER_SLUGS = {
    "OPENROUTER_API_KEY": "openrouter",
    "MOONSHOT_API_KEY": "moonshot",
    "GEMINI_API_KEY": "gemini",
}


def present_pairs(environ: Optional[Mapping[str, str]] = None) -> List[tuple]:
    env = os.environ if environ is None else environ
    result = []
    for name in PROVIDER_ENV_VARS:
        value = env.get(name)
        if value:
            result.append((name, value))
    return result


def present_env(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    return dict(present_pairs(environ))


def present_labels(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    return [PROVIDER_LABELS[name] for name in present_env(environ)]


def present_slugs(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    return [PROVIDER_SLUGS[name] for name in present_env(environ)]


def present_values(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    return [value for _, value in present_pairs(environ)]


def sanitized_env(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ if environ is None else environ)
    for name in PROVIDER_ENV_VARS:
        env.pop(name, None)
    return env


def child_env(
    environ: Optional[Mapping[str, str]] = None,
    *,
    include_provider: bool = False,
) -> Dict[str, str]:
    if include_provider:
        return dict(os.environ if environ is None else environ)
    return sanitized_env(environ)


def provider_env_names_in_values(values: List[str]) -> List[str]:
    found = []
    for entry in values:
        if not isinstance(entry, str) or "=" not in entry:
            continue
        name, value = entry.split("=", 1)
        if name in PROVIDER_ENV_VARS and value:
            found.append(name)
    return found
