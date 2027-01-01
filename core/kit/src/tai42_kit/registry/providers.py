"""The registry a process-wide list of one act's providers is, in registration order.

Registering the same provider object twice raises loudly: a double registration is a bug, never a silent second
consult or run of one provider.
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


__all__ = ["ProviderRegistry"]
