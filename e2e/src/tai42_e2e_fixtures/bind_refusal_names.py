"""The bind-refusing probe's name and its refusal line, importable without registering the probe."""

from __future__ import annotations

from typing import Final

#: The probe tool that owns a target-bind validator refusing a version baking ``refuse_bind``.
BIND_REFUSAL_PROBE: Final = "e2e_bind_refusal_probe"


def bind_refusal_line(preset: str) -> str:
    """The line the probe's validator refuses a route over ``preset`` with."""
    return f"preset {preset!r} bakes refuse_bind, which {BIND_REFUSAL_PROBE} refuses to bind"


__all__ = ["BIND_REFUSAL_PROBE", "bind_refusal_line"]
