"""The save of a publication's settings: what its body gives is written, and nothing else of the publication."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from tai42_contract.ownership import OwnershipAct
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotSupportedError, OperationFailedError
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.presets.versions import LEFT_OUT
from tai42_skeleton.operations.publications.settings_checks import (
    SettingsWithRunsAs,
    accepted_settings,
    runs_as_fields,
)
from tai42_skeleton.publications.ownership import publication_owner_write
from tai42_skeleton.publications.reach import stored_publication
from tai42_skeleton.publications.settings_store import publication_settings_store
from tai42_skeleton.publications.store import PublicationRecord, publication_store

#: What a version is published with, and no setting.
_GIVEN_AT_THE_PUBLISH = frozenset({"start", "port"})


def sent_settings(body: Mapping[str, Any]) -> SettingsWithRunsAs:
    """The settings a save's ``body`` gives; the fields it leaves out are unset on the answer."""
    if not _GIVEN_AT_THE_PUBLISH.isdisjoint(body):
        raise BadRequestError("the start command and the port are given at the publish")
    return validate_body(SettingsWithRunsAs, dict(body), "publication settings")


# jscpd:ignore-start — a caller reads one tool's description alone, so this one says itself what the create's says too
@operation(
    summary="Save a publication's settings",
    tags=["publications"],
    errors=[BadRequestError, ConflictError, NotSupportedError, OperationFailedError, *OWNER_ACT_ERRORS],
    request_model=SettingsWithRunsAs,
    response_model=SettingsWithRunsAs,
)
async def save_publication_settings(
    name: str,
    tools: list[str] = LEFT_OUT,
    runs_as: str | None = LEFT_OUT,
    domain: str | None = LEFT_OUT,
    sandbox_profile: str | None = LEFT_OUT,
    target: str | None = LEFT_OUT,
) -> SettingsWithRunsAs:
    """Save settings of the publication ``name``; no version is written, and what is live stays live.

    ``domain`` null takes the custom domain off, ``sandbox_profile`` null is the deployment's default, ``runs_as``
    null is the owner's account. ``sandbox_profile`` is an app's alone and ``target`` a page kind's. Send tools as
    the whole list; a setting left out stays as it is. Inside a session, a tool you add must be one this session can
    call. Visitors of the page call the tools as the owner: as runs_as, a key of the owner's, or as the owner's
    account.
    """
    # jscpd:ignore-end — the description is over
    given = {"tools": tools, "runs_as": runs_as, "domain": domain, "sandbox_profile": sandbox_profile, "target": target}
    sent = sent_settings(without_unset(given))
    async with publication_owner_write(name, OwnershipAct.EDIT):
        return await _save(await stored_publication(name), sent)


async def _save(record: PublicationRecord, sent: SettingsWithRunsAs) -> SettingsWithRunsAs:
    """Write what ``sent`` gives over ``record``, the settings' row and the ownership record together."""
    row = await publication_settings_store().get(record.document_id)
    ownership = record.ownership
    accepted = await accepted_settings(
        record.live.body.kind, sent, owner=ownership.owner, held_tools=row.settings.tools
    )
    if "runs_as" in sent.model_fields_set:
        ownership = ownership.rewritten(await runs_as_fields(sent.runs_as, ownership.owner))
    store = publication_store()
    async with store.transaction() as tx:
        async with publication_settings_store().held(record.document_id, tx=tx) as held:
            settings = held.row.settings.model_copy(update=accepted)
            await held.put(replace(held.row, settings=settings))
        if ownership != record.ownership:
            await store.set_ownership(record.name, ownership, tx=tx)
    return SettingsWithRunsAs(**dict(settings), runs_as=ownership.runs_as)


__all__ = ["save_publication_settings", "sent_settings"]
