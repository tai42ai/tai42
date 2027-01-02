"""The one read of a sandbox profile into a session's spec."""

from __future__ import annotations

from tai42_contract.ownership import HeldNameGoneError, OwnershipAct
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE, SANDBOX_PROFILE_KIND, SandboxProfile
from tai42_kit.ownership import held_name_gone

from tai42_skeleton.ownership.check import check_principal_act
from tai42_skeleton.sandbox_profiles.store import read_profile


async def resolve_sandbox_profile(name: str | None, *, owner: str) -> SandboxProfile:
    """The profile a record of ``owner`` runs under: the one it names, or the deployment's default for ``None``.

    Read as a use by ``owner``, whoever acts. A profile ``owner`` does not reach raises
    :class:`~tai42_contract.ownership.RecordOutOfReachError`, a disabled one
    :class:`~tai42_contract.ownership.RecordDisabledError`, and a name no profile stands under
    :class:`~tai42_contract.ownership.HeldNameGoneError`.
    """
    held = DEFAULT_SANDBOX_PROFILE if name is None else name
    profile = await read_profile(held)
    if profile is None:
        raise HeldNameGoneError(held_name_gone(SANDBOX_PROFILE_KIND.noun.one, held))
    await check_principal_act(owner, profile, OwnershipAct.USE, name=held)
    return profile


__all__ = ["resolve_sandbox_profile"]
