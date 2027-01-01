"""The error a start refuses its access-control config with."""

from __future__ import annotations

from tai42_contract.errors import CallerFacingError


class AccessControlStartError(RuntimeError, CallerFacingError):
    """A start found identity providers, routes or a public surface it refuses to serve access control with."""
