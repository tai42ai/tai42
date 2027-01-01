"""The kit's test library providers, bound until the test ends."""

from __future__ import annotations

from tai42_kit.utils.data.jq_library_provider import bind_library_provider
from tai42_kit.utils.data.jq_library_testing import BrokenLibrary, OwnerViews


def serve_owner_views(**files: str) -> list[str | None]:
    """Bind a provider giving each owner of ``files`` a library of the one file named after it, until the test ends.

    The list answered gains each owner a view is asked of, in order.
    """
    provider = OwnerViews(**files)
    bind_library_provider(provider)
    return provider.asked


def serve_broken_library() -> None:
    """Bind a provider whose library does not build, until the test ends."""
    bind_library_provider(BrokenLibrary())


__all__ = ["serve_broken_library", "serve_owner_views"]
