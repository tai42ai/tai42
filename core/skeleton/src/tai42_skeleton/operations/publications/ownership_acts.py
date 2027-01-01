"""The owner's acts on a publication as a whole: its rename, its sharing and its delete."""

from __future__ import annotations

from functools import partial

from pydantic import BaseModel, ConfigDict
from tai42_contract.ownership import OwnershipAct
from tai42_contract.publications import PUBLICATION_KIND
from tai42_contract.versioning.errors import DocumentExistsError

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS, ShareRequest, ShareWith, share_record
from tai42_skeleton.operations.publications.name_taken import name_taken
from tai42_skeleton.operations.publications.views import PublicationView, publication_view
from tai42_skeleton.publications.names import check_name
from tai42_skeleton.publications.ownership import (
    publication_owner_write,
    remove_publication,
    rewrite_publication_ownership,
    stored_publication_ownership,
)
from tai42_skeleton.publications.reach import stored_publication
from tai42_skeleton.publications.store import publication_store


class PublicationRename(BaseModel):
    """A publication's new name."""

    model_config = ConfigDict(extra="forbid")

    new_name: str


class PublicationDeleted(BaseModel):
    """The confirmation of a publication's delete."""

    name: str


@operation(
    summary="Rename a publication",
    tags=["publications"],
    errors=[BadRequestError, ConflictError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=PublicationRename,
    response_model=PublicationView,
)
async def rename_publication(name: str, new_name: str) -> PublicationView:
    """Rename the publication ``name`` to ``new_name``, its owner's act.

    Its addresses change at once: nothing answers at the old ones.
    """
    check_name(new_name, field="new_name")
    async with publication_owner_write(name, OwnershipAct.EDIT):
        try:
            await publication_store().rename(name, new_name)
        except DocumentExistsError as exc:
            raise name_taken(new_name, field="new_name") from exc
    return await publication_view(await stored_publication(new_name))


async def _share(name: str, share_with: ShareWith | None) -> PublicationView:
    await share_record(
        PUBLICATION_KIND,
        name,
        share_with,
        read=partial(stored_publication_ownership, name),
        write=partial(rewrite_publication_ownership, name),
    )
    return await publication_view(await stored_publication(name))


@operation(
    summary="Share a publication",
    tags=["publications"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=PublicationView,
)
async def share_publication(name: str, share_with: ShareWith) -> PublicationView:
    """Share the publication ``name`` with the principals named, or with ``*``, its owner's act.

    They read its record; what its address answers does not depend on it.
    """
    return await _share(name, share_with)


@operation(
    summary="Unshare a publication",
    tags=["publications"],
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=PublicationView,
)
async def unshare_publication(name: str) -> PublicationView:
    """Return the publication ``name`` to private, its owner's act."""
    return await _share(name, None)


@operation(
    summary="Delete a publication",
    tags=["publications"],
    destructive=True,
    errors=[ConflictError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=PublicationDeleted,
)
async def delete_publication(name: str) -> PublicationDeleted:
    """Delete the publication ``name`` with every version, its files and an app's sandboxes, its owner's act.

    Nothing is kept, and nothing answers at its addresses. An app a visitor's request is bringing up is not
    deleted meanwhile, and a visitor who comes during the delete meets the page of an address with nothing there.
    """
    async with publication_owner_write(name, OwnershipAct.DELETE):
        await remove_publication(name)
    return PublicationDeleted(name=name)


__all__ = [
    "PublicationDeleted",
    "PublicationRename",
    "delete_publication",
    "rename_publication",
    "share_publication",
    "unshare_publication",
]
