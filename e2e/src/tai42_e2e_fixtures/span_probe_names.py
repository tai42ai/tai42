"""The name of the span the span probe opens, importable without registering the probe."""

from __future__ import annotations

from typing import Final

#: The span ``e2e_span_probe``'s run opens through the active monitoring writer.
OWN_SPAN: Final = "e2e_span_probe.own"

__all__ = ["OWN_SPAN"]
