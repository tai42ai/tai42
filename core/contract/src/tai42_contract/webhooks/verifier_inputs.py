"""What a webhook verifier reads of a delivery's headers and of its binding's configuration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any


def header_value(headers: Mapping[str, str], name: str) -> str | None:
    """The value of the header ``name``, whatever the case of either name; ``None`` where there is none."""
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def secret_from_config(config: Mapping[str, Any]) -> bytes:
    """The secret in the environment variable that ``config["secret_env"]`` names.

    Fails CLOSED: a missing key or variable raises ``KeyError``, and an empty variable ``ValueError``,
    since an empty secret would key a signature anyone could forge.
    """
    secret_env = config["secret_env"]
    secret = os.environ[secret_env].encode("utf-8")
    if not secret:
        raise ValueError(f"webhook secret environment variable {secret_env!r} is set but empty")
    return secret


def positive_int_from_config(config: Mapping[str, Any], key: str, default: int) -> int:
    """The positive whole number ``config[key]`` holds, ``default`` where the key is absent.

    Fails CLOSED: any other value, a ``bool`` among them, raises ``ValueError`` naming the key.
    """
    value = config.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an int, got {value!r}")  # noqa: TRY004 - a wrong value of a binding's configuration is refused by ValueError, as one that is not positive is
    if value <= 0:
        raise ValueError(f"{key} must be positive, got {value!r}")
    return value
