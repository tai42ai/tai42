"""``AppPageKinds`` — registration of the page kinds a publication may front (``app.page_kinds``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from tai42_contract.publications import PublishedPageKind


@runtime_checkable
class AppPageKinds(Protocol):
    """The page-kind namespace (``app.page_kinds``)."""

    def register(self, kind: PublishedPageKind) -> None:
        """Register ``kind`` from the import of the plugin's module.

        A name that is ``files``, ``app`` or registered already raises ``ValueError``, which fails the
        import, so the plugin cannot load.
        """
        ...


__all__ = ["AppPageKinds"]
