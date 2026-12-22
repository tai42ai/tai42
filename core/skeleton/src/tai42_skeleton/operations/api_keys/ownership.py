"""Caller-authorization and policy-audit helpers for the api-keys surface."""

from __future__ import annotations

from typing import Any

from tai42_contract.access_control import UNIVERSAL_SCOPE

import tai42_skeleton.operations.api_keys as _pkg
from tai42_skeleton.access_control import management
from tai42_skeleton.operations import BadRequestError, ForbiddenError, NotFoundError
from tai42_skeleton.operations._authority import Caller, owner_of

# The package this submodule belongs to; ``ac_policy_store`` is read THROUGH it at call
# time so a package-alias ``setattr`` on this generation takes effect.


#: The edit fields that set what a key may do.
_GRANT_FIELDS = frozenset({"scopes", "condition", "policy_data"})


def refuse_owned_key_grant_change(caller: Caller) -> None:
    """Refuse a non-admin owned key any change to an API key's grants.

    No jq condition can be proven narrower than another, so a key that could rewrite its
    own or a sibling's grants could lift the narrowing its owner gave it. Raises
    ``ForbiddenError``.
    """
    if not caller.is_admin and caller.owner_claim is not None:
        raise ForbiddenError("an owned API key may not change the grants of an API key")


def _check_scope_subset(caller: Caller, scopes: list[str]) -> None:
    """A non-admin caller may only grant scopes ⊆ its OWN current scopes (a ``"*"`` caller may grant anything).

    Raises ``BadRequestError`` naming the offending scopes.
    """
    if UNIVERSAL_SCOPE in caller.policy.scopes:
        return
    excess = sorted(set(scopes) - set(caller.policy.scopes))
    if excess:
        raise BadRequestError(f"requested scopes exceed your own: {excess}")


async def _authorize_key_edit(caller: Caller, user_id: str, updates: dict[str, Any]) -> None:
    """Authorize an api-key edit before it is applied.

    Reads the stored body ONCE, and only when a check needs it (a non-admin ownership
    gate, or a ``policy_data`` edit whose owner claim must not change). Raises
    ``NotFoundError`` when the key is absent, ``ForbiddenError`` when the caller does not
    own it, is an owned key changing grants, or the edit would change the immutable owner
    claim, and ``BadRequestError`` when a non-admin's replacement scopes exceed its own. A
    no-op for an admin edit that does not touch ``policy_data``.
    """
    if _GRANT_FIELDS & updates.keys():
        refuse_owned_key_grant_change(caller)
    if not ((not caller.is_admin) or ("policy_data" in updates)):
        return
    stored_body = await management.get_policy_body(user_id)
    if stored_body is None:
        raise NotFoundError(f"user not found: {user_id!r}")
    stored_owner = owner_of(stored_body.get("policy_data"))
    if not caller.is_admin:
        if stored_owner != caller.principal:
            raise ForbiddenError("you may only edit API keys you own")
        if "scopes" in updates:
            _check_scope_subset(caller, updates["scopes"])
    if "policy_data" in updates:
        # The owner claim is a server-owned anchor the store carries forward on every edit,
        # so an absent/cleared owner is harmless (the stored one is preserved). A client
        # trying to CHANGE it to a different principal is a loud reject — ownership never
        # changes post-mint (re-mint instead).
        new_owner = owner_of(updates["policy_data"])
        if new_owner is not None and new_owner != stored_owner:
            raise ForbiddenError("the owner of an API key is immutable; re-mint to change ownership")


async def _record_policy_version(user_id: str, body: dict[str, Any]) -> None:
    """Record ``body`` — the exact policy the mutation just committed to the enforced store — as version history.

    The mutation returns the body it wrote inside its own transaction, so this
    appends that precise body to the ``ac_policy`` document (create-or-append)
    without re-reading the store: two concurrent edits A→B each record their own body
    rather than both reading B and dropping A's version. A no-op when the body is
    unchanged (e.g. a description-only key edit re-writes an identical policy
    record), so history is not polluted. Any store error propagates loudly — the
    enforced store then leads the history (the safe direction: enforcement is already
    current, since the bump ran first), and the operator is told the audit write
    failed rather than it being swallowed.
    """
    await _pkg.ac_policy_store().write(user_id, body)
