"""A test-only base whose subclasses are tools, written in another module than theirs."""

from __future__ import annotations


class Tripling:
    """An object that is called as a function is."""

    def __call__(self, number: int) -> dict[str, int]:
        """Return three times ``number``."""
        return {"number": number * 3}
