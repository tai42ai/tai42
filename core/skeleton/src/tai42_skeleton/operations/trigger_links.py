"""Trigger-link operations — mint, list, revoke and share the public capability URLs that fire a hook topic.

A trigger link is an owned record: its create is owned by the acting principal, its
``runs_as`` key — the identity its dispatch runs as, each hook it fans out to still firing
as its own — takes the ``runs_as`` write rule and is bound BEFORE the write, so a refusal
leaves no link behind; every other write is the owner's. Both mutating operations are
``authority_changing``: an agent never mints or revokes a public capability through the MCP
tool surface without an explicit ``api_tools.include``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.errors import OperationError
from tai42_contract.ownership import OwnedKindRegistration, OwnershipAct, RecordOutOfReachError, created_ownership
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.hooks import trigger_links
from tai42_skeleton.hooks.trigger_links import TRIGGER_LINK_KIND, TriggerLinkError, TriggerLinkRecord
from tai42_skeleton.operations._authority import assert_runs_as_bindable, resolve_caller
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.response_models.hooks import (
    RemovedByName,
    TriggerLinkCreated,
    TriggerLinkListView,
    TriggerLinkView,
)
from tai42_skeleton.ownership.check import records_in_reach
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.ownership.standing import creating_owner, owned_create


class TriggerLinkCreate(BaseModel):
    """Mint a trigger link for a hook ``topic``.

    ``ttl_seconds`` is REQUIRED (no default ⇒ the key must be present) and STRICT
    (``"3600"``, ``3600.0``, ``3600.5`` and bools all reject under one regime): a
    positive int is a timed link, ``null`` is a permanent link, and ``0``/negative
    is a loud 400 — expiry is the creator's explicit choice with no default and no
    product ceiling. ``runs_as`` is the key the link's dispatch runs as — the link dies
    with the key — and the creator must be allowed to delegate it; each hook the dispatch
    reaches still fires as its OWN bound key. It takes the write rule: required with
    access control on, refused with it off.
    ``require_api_key`` makes the link's door demand an authenticated principal ON TOP
    of the token — one the authentication backend admits, and, when that principal is
    governed by a ROLE, one the ordinary ``hooks``-tag level pass admits at the request's
    method (``read`` for GET, ``write`` for POST); the governing policy is the OWNER's for
    an owned key, so a key escapes that pass exactly when its governing policy is admin or
    carries no role pointer. The
    default is token-only — the QR-on-a-wall case. ``topic`` must be non-empty, the same
    rule the stored record enforces, so the mint door never writes a link its own restore
    would refuse. ``tool_kwargs`` (optional) is stored on the link and merged into every
    fired hook's input BELOW that hook's own static ``tool_kwargs``, so it supplies only
    the arguments the hook's author left unpinned — a colliding key stays the author's. A key
    it does not declare — an ownership field the platform writes among them — is refused.
    """

    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1)
    runs_as: str | None = Field(default=None, min_length=1)
    name: str | None = None
    ttl_seconds: int | None = Field(strict=True)
    tool_kwargs: dict[str, Any] | None = None
    require_api_key: bool = False


# The status → operation-error mapping shared by the three trigger-link adapters,
# mirroring how ``ClaimLinkError`` maps to the operation error surface.
_TRIGGER_ERROR_BY_STATUS: dict[int, type[OperationError]] = {
    400: BadRequestError,
    404: NotFoundError,
    409: ConflictError,
    501: NotSupportedError,
}


def _map_trigger_error(exc: TriggerLinkError) -> OperationError:
    error_cls = _TRIGGER_ERROR_BY_STATUS.get(exc.status, OperationError)
    return error_cls(exc.message)


def trigger_link_registration() -> OwnedKindRegistration:
    """The trigger link kind's ownership registration, over the trigger-link store."""

    async def read_all() -> list[tuple[str, TriggerLinkRecord]]:
        return [(link.name, link) for link in await trigger_links.held_trigger_links()]

    async def remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
        leaving = records_to_remove(owner, names, await read_all())
        for name, link in leaving.items():
            if link is None:
                continue
            try:
                await trigger_links.revoke_trigger_link(name)
            except TriggerLinkError as exc:
                # A link that expired since it was read is gone, as the removal leaves it.
                if exc.status != 404:
                    raise _map_trigger_error(exc) from exc
        return list(leaving)

    return whole_store_registration(
        TRIGGER_LINK_KIND,
        read_all=read_all,
        rewrite=lambda _name, _as_read, link: _rewrite_trigger_link(link),
        remove_with_owner=remove_with_owner,
        share_route="/api/hooks/trigger-links/{name}/share",
    )


# The CRUD lives under the ``hooks`` tag (grantable read/write). The redis hooks backend is
# required — an in-memory deployment refuses with a loud 501 (``NotSupportedError``), a
# capability the deployment does not provide, distinct from a transient 503 outage.


@operation(
    summary="Create a trigger link",
    tags=["hooks"],
    destructive=True,
    authority_changing=True,
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=TriggerLinkCreate,
    response_model=TriggerLinkCreated,
)
async def create_trigger_link(
    topic: str,
    runs_as: str | None,
    name: str | None,
    ttl_seconds: int | None,
    tool_kwargs: dict[str, Any] | None,
    require_api_key: bool = False,
) -> dict[str, Any]:
    """Mint a trigger link for ``topic``.

    ``ttl_seconds`` is the creator's explicit choice (``null`` permanent, positive
    timed; ``0``/negative → 400); a unique name is generated when omitted; a
    verifier-bound topic is refused (400); ``tool_kwargs`` rides every fire, filling
    only the arguments each fired hook's author left
    unpinned. ``runs_as`` is the key the link's dispatch runs as (the write rule: required
    with access control on, refused with it off), decided BEFORE the mint so a refusal
    leaves no live URL; the key must be one of the link's owner's. ``require_api_key`` makes
    the link's door demand an authenticated caller beside the token. Returns
    ``{"name", "trigger_path", "token", "topic", "expires_at"}``
    — the token appears ONLY here (nothing else stores or lists it).

    The link is owned by the acting principal, never a request field, and private.
    """
    caller = await resolve_caller()
    owner = creating_owner(TRIGGER_LINK_KIND)
    runs_as_fingerprint = await assert_runs_as_bindable(caller, TRIGGER_LINK_KIND.noun.one, runs_as, owner=owner)
    try:
        async with owned_create(TRIGGER_LINK_KIND):
            return await trigger_links.create_trigger_link(
                topic=topic,
                name=name,
                ttl_seconds=ttl_seconds,
                tool_kwargs=tool_kwargs,
                runs_as=runs_as,
                runs_as_fingerprint=runs_as_fingerprint,
                require_api_key=require_api_key,
                ownership=created_ownership(owner),
            )
    except TriggerLinkError as exc:
        raise _map_trigger_error(exc) from exc


@operation(
    summary="List trigger links",
    tags=["hooks"],
    errors=[NotSupportedError],
    response_model=TriggerLinkListView,
)
async def list_trigger_links() -> dict[str, Any]:
    """Every live trigger link in the caller's reach: its record plus its hash PREFIX and its derived ``trigger_auth``.

    Never a raw token (none is stored; a listed link's QR is unrecoverable by design).
    Returns ``{"items", "total"}``.
    """
    try:
        listed = await trigger_links.list_trigger_links()
    except TriggerLinkError as exc:
        raise _map_trigger_error(exc) from exc
    reached = await records_in_reach((row, row.record) for row in listed)
    items = [
        TriggerLinkView(
            **row.record.model_dump(), token_hash_prefix=row.token_hash_prefix, trigger_auth=row.trigger_auth
        ).model_dump(mode="json")
        for row, _ in reached
    ]
    return {"items": items, "total": len(items)}


@operation(
    summary="Delete a trigger link",
    tags=["hooks"],
    destructive=True,
    authority_changing=True,
    errors=[*OWNER_ACT_ERRORS, NotSupportedError],
    response_model=RemovedByName,
)
async def delete_trigger_link(name: str) -> dict[str, Any]:
    """Revoke a trigger link by name, its owner's act — immediate and DURABLE.

    A permanent tombstone keeps a restored backup from re-arming it. A link not in the
    caller's reach is a loud 404. Returns ``{"removed", "name"}``.
    """
    async with owners_write(TRIGGER_LINK_KIND, name, OwnershipAct.DELETE, read=lambda: _reached_trigger_link(name)):
        try:
            await trigger_links.revoke_trigger_link(name)
        except TriggerLinkError as exc:
            raise _map_trigger_error(exc) from exc
    return {"removed": True, "name": name}


@operation(
    summary="Share a trigger link",
    tags=["hooks"],
    errors=[BadRequestError, *OWNER_ACT_ERRORS, NotSupportedError],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_trigger_link(name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the trigger link ``name`` with the principals named, or with ``*``, its owner's act."""
    return await share_record(
        TRIGGER_LINK_KIND,
        name,
        share_with,
        read=lambda: _reached_trigger_link(name),
        write=_rewrite_trigger_link,
    )


@operation(
    summary="Unshare a trigger link",
    tags=["hooks"],
    errors=[*OWNER_ACT_ERRORS, NotSupportedError],
    response_model=SharedRecordView,
)
async def unshare_trigger_link(name: str) -> SharedRecordView:
    """Return the trigger link ``name`` to private, its owner's act."""
    return await share_record(
        TRIGGER_LINK_KIND,
        name,
        None,
        read=lambda: _reached_trigger_link(name),
        write=_rewrite_trigger_link,
    )


async def _reached_trigger_link(name: str) -> TriggerLinkRecord:
    try:
        link = await trigger_links.get_trigger_link(name)
    except TriggerLinkError as exc:
        raise _map_trigger_error(exc) from exc
    if link is None:
        raise RecordOutOfReachError(TRIGGER_LINK_KIND, name)
    return link


async def _rewrite_trigger_link(link: TriggerLinkRecord) -> None:
    try:
        await trigger_links.rewrite_trigger_link(link)
    except TriggerLinkError as exc:
        if exc.status == 404:
            raise RecordOutOfReachError(TRIGGER_LINK_KIND, link.name) from exc
        raise _map_trigger_error(exc) from exc
