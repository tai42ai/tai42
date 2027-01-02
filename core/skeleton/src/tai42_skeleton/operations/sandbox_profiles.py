"""The sandbox profiles' operations: the reads in reach, an administrator's create and edit, the owner's acts."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import (
    OwnerEndedError,
    OwnershipAct,
    OwnerUnboundError,
    RecordOutOfReachError,
    created_ownership,
)
from tai42_contract.sandbox import SandboxError, SandboxNetwork, SandboxSpecRejectedError, SandboxUnavailableError
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND, ProfileView, SandboxProfile
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, ForbiddenError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    USE_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.presets.versions import LEFT_OUT
from tai42_skeleton.operations.response_models.sandbox import (
    SandboxProfileCreate,
    SandboxProfileDeleted,
    SandboxProfileEdit,
    SandboxProfileListView,
)
from tai42_skeleton.ownership.check import check_act, check_share_with, records_in_reach
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.ownership.standing import owned_create
from tai42_skeleton.sandbox_profiles.ownership import rewrite_profile_ownership, stored_profile
from tai42_skeleton.sandbox_profiles.store import create_profile, delete_profile, edit_profile, list_profiles
from tai42_skeleton.sessions.network_tier import ceiling_refusal


def _view(profile: SandboxProfile) -> ProfileView:
    return ProfileView.model_validate(profile, from_attributes=True)


@operation(summary="List the sandbox profiles", tags=["sandbox"], response_model=SandboxProfileListView)
async def list_sandbox_profiles() -> SandboxProfileListView:
    """List the sandbox profiles in the caller's reach, in name order, each with its limits and whose it is."""
    stored = ((profile.name, profile) for profile in await list_profiles())
    reached = await records_in_reach(stored)
    return SandboxProfileListView(items=[_view(profile) for _, profile in reached])


@operation(
    summary="Read a sandbox profile",
    tags=["sandbox"],
    errors=[NotSupportedError, *USE_ERRORS],
    response_model=ProfileView,
)
async def get_sandbox_profile(name: str) -> ProfileView:
    """The sandbox profile ``name``, one in the caller's reach, with its limits and whose it is."""
    profile = await stored_profile(name)
    await check_act(profile, OwnershipAct.READ, name=name)
    return _view(profile)


def _checked(fields: Mapping[str, Any]) -> SandboxProfile:
    """The record ``fields`` make; a value it refuses is a ``400`` naming its ``field``."""
    try:
        return SandboxProfile.model_validate(fields)
    except ValidationError as exc:
        first = exc.errors()[0]
        # A validator's own error is told as it is written, without what pydantic puts before it.
        text = first.get("ctx", {}).get("error") or refusals_text(SandboxProfile, exc)
        raise BadRequestError(str(text), extra={"field": str(first["loc"][0])}) from exc


def _refuse_above_ceiling(network: SandboxNetwork | None) -> None:
    refusal = None if network is None else ceiling_refusal(network)
    if refusal is not None:
        raise BadRequestError(refusal, extra={"field": "network"})


async def _refuse_unheld_caps(cpu: float | None, memory_mb: int | None) -> None:
    """Refuse a cap given that the sandbox provider cannot hold, in its own words.

    With no provider registered there is none to ask, and a session's create asks the one bound later.
    """
    if cpu is None and memory_mb is None:
        return
    try:
        sandbox = tai42_app.sandboxes.require_sandbox()
    except SandboxUnavailableError:
        return
    try:
        await sandbox.refuse_unheld_caps(cpu=cpu, memory_mb=memory_mb)
    except SandboxSpecRejectedError as exc:
        raise BadRequestError(str(exc)) from exc
    except SandboxError as exc:
        raise UnavailableError(str(exc)) from exc


@operation(
    summary="Create a sandbox profile",
    tags=["sandbox"],
    authority_changing=True,
    errors=[
        BadRequestError,
        ConflictError,
        ForbiddenError,
        NotSupportedError,
        OwnerEndedError,
        OwnerUnboundError,
        UnavailableError,
    ],
    request_model=SandboxProfileCreate,
    response_model=ProfileView,
)
async def create_sandbox_profile(
    name: str,
    idle_seconds: int,
    description: str = "",
    network: SandboxNetwork | None = None,
    cpu: float | None = None,
    memory_mb: int | None = None,
    disk_class: str | None = None,
    share_with: ShareWith | None = None,
) -> ProfileView:
    """Create the sandbox profile ``name``, the caller's own, private or shared with ``share_with``; it is not renamed.

    ``network`` left out is the most the reach of a session's person allows; ``cpu`` (cores), ``memory_mb`` (MiB) and
    ``disk_class`` left out are the sandbox provider's defaults.
    """
    async with owned_create(SANDBOX_PROFILE_KIND) as owner:
        now = datetime.now(UTC)
        profile = _checked(
            {
                **created_ownership(owner),
                "name": name,
                "description": description,
                "network": network,
                "cpu": cpu,
                "memory_mb": memory_mb,
                "disk_class": disk_class,
                "idle_seconds": idle_seconds,
                "created_at": now,
                "updated_at": now,
            }
        )
        _refuse_above_ceiling(network)
        await _refuse_unheld_caps(cpu, memory_mb)
        await check_share_with(share_with)
        created = await create_profile(profile.reshared(share_with))
    if created is None:
        raise ConflictError(f"{SANDBOX_PROFILE_KIND.noun.one} {name} already exists", extra={"field": "name"})
    return _view(created)


@operation(
    summary="Edit a sandbox profile",
    tags=["sandbox"],
    destructive=True,
    authority_changing=True,
    errors=[BadRequestError, NotSupportedError, RecordOutOfReachError, UnavailableError],
    request_model=SandboxProfileEdit,
    response_model=ProfileView,
)
async def edit_sandbox_profile(
    name: str,
    description: str | None = None,
    network: SandboxNetwork | None = LEFT_OUT,
    cpu: float | None = LEFT_OUT,
    memory_mb: int | None = LEFT_OUT,
    disk_class: str | None = LEFT_OUT,
    idle_seconds: int | None = None,
) -> ProfileView:
    """Change the values of the sandbox profile ``name``, whoever owns it; a field left out is kept.

    ``network``, ``cpu``, ``memory_mb`` and ``disk_class`` given as null are cleared. The change reaches every session
    made after it.
    """
    values = without_unset({"network": network, "cpu": cpu, "memory_mb": memory_mb, "disk_class": disk_class})
    kept_on_null = {"description": description, "idle_seconds": idle_seconds}
    values.update({field: value for field, value in kept_on_null.items() if value is not None})
    standing = await stored_profile(name)
    _checked({**standing.model_dump(), **values})
    _refuse_above_ceiling(values.get("network"))
    # A cap sent back as it stands is not this edit's.
    changed = {field: value for field, value in values.items() if value != getattr(standing, field)}
    await _refuse_unheld_caps(changed.get("cpu"), changed.get("memory_mb"))
    edited = await edit_profile(name, values)
    if edited is None:
        raise RecordOutOfReachError(SANDBOX_PROFILE_KIND, name)
    return _view(edited)


@operation(
    summary="Delete a sandbox profile",
    tags=["sandbox"],
    destructive=True,
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SandboxProfileDeleted,
)
async def delete_sandbox_profile(name: str) -> SandboxProfileDeleted:
    """Delete the sandbox profile ``name``, its owner's act.

    What names it stands, and is refused at its next open or start.
    """
    async with owners_write(SANDBOX_PROFILE_KIND, name, OwnershipAct.DELETE, read=lambda: stored_profile(name)):
        if not await delete_profile(name):
            raise RecordOutOfReachError(SANDBOX_PROFILE_KIND, name)
    return SandboxProfileDeleted(name=name)


async def _share(name: str, share_with: ShareWith | None) -> SharedRecordView:
    return await share_record(
        SANDBOX_PROFILE_KIND,
        name,
        share_with,
        read=lambda: stored_profile(name),
        write=rewrite_profile_ownership,
    )


@operation(
    summary="Share a sandbox profile",
    tags=["sandbox"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_sandbox_profile(name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the sandbox profile ``name`` with the principals named, or with ``*``, its owner's act."""
    return await _share(name, share_with)


@operation(
    summary="Unshare a sandbox profile",
    tags=["sandbox"],
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_sandbox_profile(name: str) -> SharedRecordView:
    """Return the sandbox profile ``name`` to private, its owner's act."""
    return await _share(name, None)


__all__ = [
    "create_sandbox_profile",
    "delete_sandbox_profile",
    "edit_sandbox_profile",
    "get_sandbox_profile",
    "list_sandbox_profiles",
    "share_sandbox_profile",
    "unshare_sandbox_profile",
]
