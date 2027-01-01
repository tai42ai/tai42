"""The registry each process-wide list of an act's providers is: its referees or its cascades, in order.

Registering the same provider object twice raises loudly — a double registration is a bug, never a silent
duplicate consult or a second run of one cascade. The platform does not order the providers of one act among
themselves.

Every ``start()`` resets each registry, so a reload re-imports the tool modules and registers their providers
again; the platform's own referees register again through their startup and reload handler.
"""

from __future__ import annotations

from typing import ClassVar


class ProviderRegistry[P]:
    """The providers of one act, in registration order; a subclass names what one is."""

    noun: ClassVar[str]

    def __init__(self) -> None:
        """Start with no registered provider."""
        self._providers: list[P] = []

    def register(self, provider: P) -> None:
        """Register ``provider``; raise ``ValueError`` where that object is already registered."""
        if provider in self._providers:
            raise ValueError(f"this {self.noun} is already registered")
        self._providers.append(provider)

    def all(self) -> list[P]:
        """Every registered provider, in registration order."""
        return list(self._providers)

    def reset(self) -> None:
        """Drop every registered provider."""
        self._providers.clear()
