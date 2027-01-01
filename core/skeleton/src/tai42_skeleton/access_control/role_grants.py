"""The LIVE role→grant-map resolution + the shared per-tag enforcement decision.

Editing a role affects EVERY holder LIVE: a user's enforced policy carries a separate
role-name POINTER (``policy_data[ROLE_POINTER_KEY]``, never the policy condition — that
would collide with the admin discriminator), read here to fetch the CURRENT stored role.
The lookup rides a VERSION-KEYED cache busted by ``bump_policy_version`` on any role edit,
so a live edit lands on the next request with no uncached hot-path store read. The grant
map is read off the stored role at every call
(:func:`~tai42_skeleton.access_control.role_surface.served_grants`), so a role with no map of
its own follows the committed route generation with no bump.

:func:`role_level_decision_for_route` is the ONE shared per-tag decision the request gate
(:mod:`~tai42_skeleton.access_control.backend`), the capability projection
(:mod:`~tai42_skeleton.access_control.projection`) and the tool edge
(:mod:`~tai42_skeleton.authz.check`) all consume, so the projection can never advertise a
door the gate would deny and an operation is fenced identically as route or as tool. The
edges differ only in how the route reaches it: a real request path that resolves to no
registered route is not level-governed, while the tool edge pins the operation's own
registered route first — its path is synthesized from caller-supplied arguments, so an
unresolvable path there is a denial, not an ungated route.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.settings import register_settings_reset
from tai42_kit.utils.async_cache import AsyncCache

from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.role_gate import (
    DenialCause,
    RoleGrants,
    grant_map_admits,
)
from tai42_skeleton.access_control.settings import AccessControlSettings, access_control_settings
from tai42_skeleton.access_control.user import is_admin_policy

if TYPE_CHECKING:
    from tai42_skeleton.access_control.roles import StoredRole
    from tai42_skeleton.app.route_registry.metadata import RouteMetadata


async def _read_stored_role(role_name: str) -> StoredRole:
    # A missing/deleted role raises ``DocumentNotFoundError`` — a fail-closed deny at
    # the caller, never a silent empty grant that would read as "no access" yet not
    # distinguish a genuinely deleted role.
    from tai42_skeleton.access_control.roles import StoredRole, role_store

    return StoredRole(**await role_store().get_active_body(role_name))


_role_cache: AsyncCache[tuple[str, int], StoredRole] | None = None


def _get_role_cache(settings: AccessControlSettings) -> AsyncCache[tuple[str, int], StoredRole]:
    """The memoized version-keyed stored-role cache, mirroring ``PolicyEnforcer``'s policy cache (same size/ttl bound).

    Version participates in the key, so a role edit's version bump yields a fresh slot — a cross-worker miss
    that re-reads the CURRENT stored role once and re-caches.
    """
    global _role_cache
    if _role_cache is None:
        _role_cache = AsyncCache(maxsize=settings.cache_size, ttl=settings.cache_ttl_seconds)
    return _role_cache


@register_settings_reset
def reset_role_grants_cache() -> None:
    """Drop the memoized stored-role cache so a fresh settings object (or a test) rebuilds it.

    Mirrors the sibling ``@register_settings_reset`` caches.
    """
    global _role_cache
    _role_cache = None


async def resolve_role_grants(role_name: str, version: int) -> RoleGrants:
    """The grant map the role serves now: the stored role from the version-keyed cache, its map read at this call.

    Raises ``DocumentNotFoundError`` when the role does not exist (fail-closed deny).
    """
    from tai42_skeleton.access_control.role_surface import served_grants

    settings = access_control_settings()
    # ``version`` keys the cache only (a role edit bumps it, forcing a fresh read of the CURRENT
    # stored role); the read itself is version-independent.
    role = await _get_role_cache(settings).get_or_load((role_name, version), lambda: _read_stored_role(role_name))
    return served_grants(role)


async def role_level_decision_for_route(
    policy: AccessPolicy,
    owner_policy: AccessPolicy | None,
    meta: RouteMetadata,
    method: str,
    version: int,
) -> tuple[bool, DenialCause | None]:
    """The shared per-tag LEVEL decision over an ALREADY-RESOLVED registered route.

    The term is intersected with the base-tier jq and the owner second-pass at the enforcement site.

    * A ``fenced``/``secret`` route is decided FIRST on the EFFECTIVE (owner-attenuated)
      admin verdict: an admin principal's own key is admin because the owner is, while a
      non-admin owner's broad owned key inherits the owner's jq base and is denied — so a
      non-admin can never delegate fence access by minting a broad owned key. The fence is
      never grantable.
    * On a grantable route the GOVERNING role (:func:`governing_grants`) decides. An
      ``allow_all``/admin governing role skips the pass entirely (admin is everything,
      un-lockable).
    * Otherwise the route is grantable. A governing role with NO pointer is not
      level-governed (its reach is the jq base); a pointer naming a MISSING/deleted role
      is a fail-closed DENY. A route declared ``self_service`` is not level-governed
      either: its reach is the base-tier jq, which admits it on the same
      declaration. Any other route needs the governing role's per-tag level to satisfy
      the method's derived action.

    Returns ``(allowed, cause)``; ``cause`` names the internal denial reason on a deny.
    """
    if meta.action in ("fenced", "secret"):
        # Fence-exemption follows the EFFECTIVE (owner-attenuated) admin verdict: an admin
        # principal's own key is admin because the owner is, while a non-admin owner's broad
        # owned key inherits the owner's jq base and is denied — so a non-admin can never
        # delegate fence access by minting a condition-free ``["*"]`` owned key.
        if is_admin_policy(policy, owner_policy):
            return True, None
        return False, DenialCause.HARD_FENCE

    try:
        grants = await governing_grants(policy, owner_policy, version)
    except DocumentNotFoundError:
        # The pointer names a role that no longer exists — deny fail-closed (LIVE:
        # deleting a role denies its holders on their next request).
        return False, DenialCause.LEVEL_MISS
    if grants is None or meta.self_service:
        return True, None
    return grant_map_admits(meta, method, grants)


async def governing_grants(policy: AccessPolicy, owner_policy: AccessPolicy | None, version: int) -> RoleGrants | None:
    """The grant map of the role that governs a principal's per-tag levels, or ``None`` when no level governs it.

    The GOVERNING role is the OWNER's for an owned key (keys inherit the owner's role grant
    map — no per-key grant), else the principal's own — always a TOP-LEVEL principal, so it
    carries no owner policy of its own. ``None`` for an ``allow_all``/admin governing role
    (admin is everything) and for a governing policy with no role pointer (its reach is the
    jq base). Raises ``DocumentNotFoundError`` when the pointer names a missing/deleted role;
    the caller denies on it.
    """
    governing = owner_policy if owner_policy is not None else policy
    if is_admin_policy(governing, None):
        return None

    role_name = governing.policy_data.get(ROLE_POINTER_KEY)
    if role_name is None:
        return None
    return await resolve_role_grants(role_name, version)
