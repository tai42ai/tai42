"""The sandbox profile kind's ownership: its stored record, its registration."""

from __future__ import annotations

from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND, SandboxProfile
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.sandbox_profiles.store import (
    list_profiles,
    read_profile,
    remove_profiles_of,
    write_profile_ownership,
)


async def stored_profile(name: str) -> SandboxProfile:
    """The sandbox profile ``name``; a name no profile stands under is out of reach."""
    profile = await read_profile(name)
    if profile is None:
        raise RecordOutOfReachError(SANDBOX_PROFILE_KIND, name)
    return profile


async def rewrite_profile_ownership(profile: SandboxProfile) -> None:
    """Store ``profile``'s ownership fields; a profile that no longer stands is out of reach."""
    if not await write_profile_ownership(profile):
        raise RecordOutOfReachError(SANDBOX_PROFILE_KIND, profile.name)


async def _read_all() -> list[tuple[str, SandboxProfile]]:
    return [(profile.name, profile) for profile in await list_profiles()]


def sandbox_profile_registration() -> OwnedKindRegistration:
    """The sandbox profile kind's registration with the ownership registry."""
    return whole_store_registration(
        SANDBOX_PROFILE_KIND,
        read_all=_read_all,
        rewrite=lambda _name, _as_read, profile: rewrite_profile_ownership(profile),
        remove_with_owner=remove_profiles_of,
        share_route="/api/sandbox/profiles/{name}/share",
    )


__all__ = [
    "rewrite_profile_ownership",
    "sandbox_profile_registration",
    "stored_profile",
]
