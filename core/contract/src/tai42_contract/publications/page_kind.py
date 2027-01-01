"""``PublishedPageKind`` — the plug point of a plugin whose page a publication gives an address of its own."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable


@runtime_checkable
class PublishedPageKind(Protocol):
    """One kind of page the platform serves on its own host, fronted by a publication for a target.

    A target is the kind's own word for which of its pages is published; the platform never reads it.
    """

    @property
    def name(self) -> str:
        """The kind's name, the ``kind`` of its publications."""
        ...

    @property
    def label(self) -> str:
        """The kind's name as a person reads it."""
        ...

    @property
    def target_help(self) -> str:
        """What a person gives as the target."""
        ...

    @property
    def path_prefixes(self) -> Sequence[str]:
        """Every path prefix the page calls on the host that served it."""
        ...

    def page_path(self, target: str) -> str:
        """The platform path of the page of ``target``, as a request names it: each segment percent-encoded."""
        ...

    async def check_target(self, target: str | None, *, owner: str) -> str:
        """The target to store where the principal ``owner`` may publish ``target``.

        A target it refuses, ``None`` among them, raises ``ValueError`` with the kind's own words.
        """
        ...


__all__ = ["PublishedPageKind"]
