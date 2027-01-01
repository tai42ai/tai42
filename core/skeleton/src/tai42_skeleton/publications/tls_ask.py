"""The front door's question before it gets a certificate for a host: whether a publication is served there."""

from __future__ import annotations

from tai42_skeleton.publications.publishing_read import publishing_configured
from tai42_skeleton.publications.store import publication_store


async def is_served_custom_domain(host: str) -> bool:
    """Whether ``host``, in any letter case, is the custom domain of an enabled publication.

    None is while publishing is off.
    """
    if not publishing_configured():
        return False
    publication = await publication_store().by_domain(host.lower())
    return publication is not None and publication.ownership.enabled


__all__ = ["is_served_custom_domain"]
