"""How a session attach reconnects after a lost connection: how long it waits, and how many times in a row.

Each resolves from its flag, then its environment variable, then its default.
"""

from __future__ import annotations

import os

import typer

from tai42_cli.context import resolve_seconds

RECONNECT_INTERVAL_ENV = "TAI_CLI_RECONNECT_INTERVAL_SECONDS"
RECONNECT_ATTEMPTS_ENV = "TAI_CLI_RECONNECT_ATTEMPTS"

DEFAULT_RECONNECT_INTERVAL_SECONDS = 1.0
DEFAULT_RECONNECT_ATTEMPTS = 10


def resolve_reconnect_interval(override: float | None) -> float:
    """The seconds between two reconnects; a non-numeric, non-positive or non-finite value raises loudly."""
    return resolve_seconds(
        override,
        name="reconnect interval",
        flag="--reconnect-interval",
        env=RECONNECT_INTERVAL_ENV,
        default=DEFAULT_RECONNECT_INTERVAL_SECONDS,
    )


def resolve_reconnect_attempts(override: int | None) -> int:
    """How many reconnects in a row are made; a non-whole or non-positive number raises loudly."""
    if override is not None:
        return _positive_attempts(override, source="--reconnect-attempts")
    from_env = os.environ.get(RECONNECT_ATTEMPTS_ENV)
    if from_env:
        try:
            value = int(from_env)
        except ValueError as exc:
            raise typer.BadParameter(f"{from_env!r} is not a whole number", param_hint=RECONNECT_ATTEMPTS_ENV) from exc
        return _positive_attempts(value, source=RECONNECT_ATTEMPTS_ENV)
    return DEFAULT_RECONNECT_ATTEMPTS


def _positive_attempts(value: int, *, source: str) -> int:
    if value <= 0:
        raise typer.BadParameter(f"reconnect attempts must be a positive whole number, got {value}", param_hint=source)
    return value


__all__ = [
    "DEFAULT_RECONNECT_ATTEMPTS",
    "DEFAULT_RECONNECT_INTERVAL_SECONDS",
    "RECONNECT_ATTEMPTS_ENV",
    "RECONNECT_INTERVAL_ENV",
    "resolve_reconnect_attempts",
    "resolve_reconnect_interval",
]
