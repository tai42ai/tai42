"""The ownership registry — every owned kind's registration, by its key, behind ``app.ownership``.

Reset on every ``start()`` so a reload re-imports the modules that register and each registers
again; a key registered twice within one load raises.
"""

from __future__ import annotations

from tai42_contract.ownership import OwnedKindRegistration


class OwnershipRegistry:
    """The key-to-:class:`OwnedKindRegistration` map of one serving generation."""

    def __init__(self) -> None:
        """Start with no kind registered."""
        self._registrations: dict[str, OwnedKindRegistration] = {}

    def register(self, registration: OwnedKindRegistration) -> None:
        """Register ``registration`` under its kind's key; raise ``ValueError`` if the key is taken."""
        key = registration.kind.key
        if key in self._registrations:
            raise ValueError(f"owned kind {key!r} is already registered")
        self._registrations[key] = registration

    def get(self, key: str) -> OwnedKindRegistration:
        """The registration of the kind ``key``; raise ``KeyError`` if no kind of that key is registered."""
        try:
            return self._registrations[key]
        except KeyError:
            raise KeyError(f"unknown owned kind {key!r} (registered: {sorted(self._registrations)})") from None

    def registrations(self) -> list[OwnedKindRegistration]:
        """Every registration, in key order."""
        return [self._registrations[key] for key in sorted(self._registrations)]

    def reset(self) -> None:
        """Clear every registration, so a reload registers again from empty."""
        self._registrations.clear()
