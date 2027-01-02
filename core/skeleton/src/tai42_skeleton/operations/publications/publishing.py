"""The read of the deployment's publishing facts."""

from __future__ import annotations

from typing import Literal, cast

from pydantic import BaseModel

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.publications.kinds import installed_page_kinds
from tai42_skeleton.publications.publishing_read import publishing_facts
from tai42_skeleton.settings.public_base_url import public_base_url_settings


class PageKindView(BaseModel):
    """A page kind the deployment has: its name, its label and what a person gives as its target."""

    name: str
    label: str
    target_help: str


class PublishingView(BaseModel):
    """The publish domain in force and where it comes from, the platform's own address, and the page kinds.

    ``scheme`` and ``platform_host`` are those of ``base_url``, the deployment's public base URL.
    """

    domain: str
    source: Literal["setting", "platform_host"]
    scheme: str
    platform_host: str
    base_url: str
    kinds: list[PageKindView]


@operation(
    summary="Get the publishing facts",
    tags=["publications"],
    errors=[NotSupportedError],
    response_model=PublishingView,
)
async def get_publishing() -> PublishingView:
    """The domain publications stand under, where it is set, and the page kinds beside ``files`` and ``app``."""
    facts = publishing_facts()
    return PublishingView(
        domain=facts.domain,
        source=facts.source,
        scheme=facts.scheme,
        platform_host=facts.platform_host,
        # Publishing is on only while the base URL is set.
        base_url=cast("str", public_base_url_settings().base_url),
        kinds=[
            PageKindView(name=kind.name, label=kind.label, target_help=kind.target_help)
            for kind in installed_page_kinds()
        ],
    )


__all__ = ["PageKindView", "PublishingView", "get_publishing"]
