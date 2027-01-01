"""The READ reach over feature tags of the acting caller, or of a named account.

A tag is readable when the gate would answer the principal's read on a route under it: the same
governing-role grant map (:func:`~tai42_skeleton.access_control.role_grants.governing_grants`)
and level rule (:func:`~tai42_skeleton.access_control.role_gate.level_satisfies`) the
per-route decision applies, over the tags a role's level can open
(:func:`~tai42_skeleton.access_control.role_surface.grantable_feature_tags`), and the tags whose every
read is open to everyone signed in
(:func:`~tai42_skeleton.access_control.role_surface.open_read_feature_tags`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from tai42_contract.versioning.errors import DocumentNotFoundError

from tai42_skeleton.access_control.policy import policy_enforcer
from tai42_skeleton.access_control.role_gate import level_satisfies
from tai42_skeleton.access_control.role_grants import governing_grants
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.standing import STANDING_REFUSALS, Standing, StandingDenied, resolve_standing
from tai42_skeleton.access_control.user import bound_identity
from tai42_skeleton.operations.errors import PermissionDeniedError


async def readable_feature_tags(tags: Collection[str]) -> frozenset[str]:
    """The tags among ``tags`` the bound identity's key (or account) may READ.

    - Access control off: every tag (the HTTP edge runs no gate either).
    - An admin caller: every tag.
    - No caller bound with access control on: none (fail-closed).
    - Otherwise the caller's standing is resolved at one policy version; a principal that
      cannot carry authority raises ``PermissionDeniedError``. A role pointer naming a deleted
      role reads none (the gate denies its holders every route). A tag whose every read is
      self-service is readable whatever the role. Any other is readable iff a role's level can
      open it and the governing role's level on it satisfies ``read``; a principal no level
      governs reads every tag a level can open. A tag neither opens (a read of it admin-only and
      no route a level opens, or none served by this deployment) is an admin's alone.
    """
    asked = frozenset(tags)
    if not asked or not access_control_settings().enable:
        return asked
    identity = bound_identity()
    if identity is not None and identity.is_admin:
        return asked
    if identity is None or identity.user_id is None:
        return frozenset()
    try:
        standing, version = await _resolved_standing(identity.user_id, verified_claims=identity.claims)
    except StandingDenied as denied:
        raise PermissionDeniedError(STANDING_REFUSALS[denied.reason]) from denied
    return await _granted_reads(standing, version, asked)


async def principal_readable_feature_tags(principal: str, tags: Collection[str]) -> frozenset[str]:
    """The tags among ``tags`` the account ``principal`` may READ, as :func:`readable_feature_tags` reads a caller's.

    Its standing is its stored policy's alone: an admin reads every tag, and a principal that cannot carry authority,
    a disabled one among them, reads none.
    """
    asked = frozenset(tags)
    if not asked or not access_control_settings().enable:
        return asked
    try:
        standing, version = await _resolved_standing(principal, verified_claims=None)
    except StandingDenied:
        return frozenset()
    if standing.is_admin:
        return asked
    return await _granted_reads(standing, version, asked)


async def _resolved_standing(user_id: str, *, verified_claims: Mapping[str, Any] | None) -> tuple[Standing, int]:
    """``user_id``'s standing at the current policy version, and that version."""
    enforcer = policy_enforcer(access_control_settings())
    version = await enforcer.current_policy_version()
    return await resolve_standing(enforcer, user_id, version=version, verified_claims=verified_claims), version


async def _granted_reads(standing: Standing, version: int, asked: frozenset[str]) -> frozenset[str]:
    """The tags of ``asked`` that ``standing`` reads at ``version``: by its governing role, or open to every role."""
    from tai42_skeleton.access_control.role_surface import grantable_feature_tags, open_read_feature_tags

    try:
        grants = await governing_grants(standing.policy, standing.owner_policy, version)
    except DocumentNotFoundError:
        return frozenset()
    open_to_all = asked & open_read_feature_tags()
    grantable = asked & grantable_feature_tags()
    if grants is None:
        return open_to_all | grantable
    return open_to_all | frozenset(tag for tag in grantable if level_satisfies(grants.get(tag, "none"), "read"))
