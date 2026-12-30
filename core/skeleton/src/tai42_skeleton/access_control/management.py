"""Provisioning surface over the access-control policy store.

The auth gate (``policy``/``verifier`` + the identity provider) is the read side:
it resolves an inbound key to an identity, loads that identity's policy, and maps a
request path to a scope id. This module is the write side's CRUD an operator UI drives
to wire routes to scopes, read and restore policies, and manage principal rows; the
api-key mint / edit / revoke orchestration is
:mod:`~tai42_skeleton.access_control.api_key_lifecycle`.

Two backends are reached here, each owning a distinct slice of state:

- The POLICY RULES (scopes, route/pattern mappings, per-user policy bodies, principal
  rows) live in Postgres — the
  :class:`~tai42_skeleton.access_control.store.PostgresAccessControlStore` this module
  delegates every policy op to. It is the ONLY policy store. The plain-Redis
  ``ac:policy_version`` cache-buster is bumped through
  :mod:`~tai42_skeleton.access_control.policy_version` by every writer here after its
  committed change (once per
  :func:`~tai42_skeleton.access_control.policy_version.policy_write_batch` inside one), so
  no caller has to remember the invalidation.
- The api-key IDENTITY records are OWNED by the active identity provider plugin, reached
  ONLY through the ``ApiKeyIdentityProvider`` API resolved through the module-level
  registry the runtime auth adapter uses — this module never imports the plugin nor
  touches ``ac:key:*``. It resolves the mint-capable provider, asks it for one user's record
  to classify a key, and reads its enumeration to list provisioned keys.

Backend errors are never swallowed — they propagate so a failed provisioning op is
loud.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import TYPE_CHECKING, Any, Literal

from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.access_control.identity import ApiKeyIdentityProvider, IdentityProvider
from tai42_contract.template import TemplatedText
from tai42_kit.access_control.registry import get_identity_provider_factory

from tai42_skeleton.access_control import policy_version
from tai42_skeleton.access_control.settings import AccessControlSettings, access_control_settings
from tai42_skeleton.access_control.store import (
    KeepPattern,
    RouteChange,
    RouteRow,
    access_control_store,
    public_route,
    scope_route,
)
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone
from tai42_skeleton.storage.references import assert_templates_recorded
from tai42_skeleton.template.stored_refs import condition_template_refs

if TYPE_CHECKING:
    from tai42_skeleton.access_control.principals_mixin import PrincipalGuard

type ApiKeyState = Literal["absent", "live", "orphaned", "account"]
"""What the policy store and the identity provider hold for one user id (:func:`api_key_state`)."""

logger = logging.getLogger(__name__)


def is_minted_policy(body: Mapping[str, Any]) -> bool:
    """Whether a policy ``body`` was minted as an api key.

    The single marker is a NON-NULL :data:`KEY_FINGERPRINT_CLAIM` value in
    ``policy_data``: every mint stamps it and every edit/rollback carries it, while a
    role-assigned account row never has one. A JSON ``null`` under the claim does not
    count as minted — the value must be present and non-null, matching the store's
    ``list_minted_policies`` selection.
    """
    return (body.get("policy_data") or {}).get(KEY_FINGERPRINT_CLAIM) is not None


def _settings() -> AccessControlSettings:
    return access_control_settings()


def _resolve_provider(name: str) -> IdentityProvider:
    """Build the provider named ``name`` through the module-level registry.

    The SAME path the runtime auth adapter uses (never a direct import of the plugin). An
    unregistered name raises LOUDLY (``KeyError`` out of the registry).
    """
    return get_identity_provider_factory(name)(_settings())


def _identity_provider() -> ApiKeyIdentityProvider:
    """Resolve the FIRST mint-capable identity provider in the configured chain.

    Walks ``auth_providers`` in order and returns the first that implements
    ``ApiKeyIdentityProvider`` — the provider owns the identity record; this surface
    orchestrates it for the record half and delegates the policy half to the PG store.

    An unregistered provider name raises LOUDLY (``KeyError`` out of the registry) — a
    management op must never run when access control resolves no identity provider.
    When NO configured provider is mint-capable (a validator-only deployment), raise
    ``TypeError`` naming the chain — the loud behavior the capabilities route surfaces
    ahead of a mint attempt rather than a raw 500 at mint time.
    """
    s = _settings()
    chain = s.resolved_auth_providers()
    for name in chain:
        provider = _resolve_provider(name)
        if isinstance(provider, ApiKeyIdentityProvider):
            return provider
    raise TypeError(
        f"no configured identity provider {chain!r} implements ApiKeyIdentityProvider; "
        "the api-key provisioning surface requires a key-minting provider"
    )


def provider_capabilities() -> list[tuple[str, bool]]:
    """Each configured provider as ``(name, mintable)``, ``mintable`` iff it implements ``ApiKeyIdentityProvider``.

    The capabilities route surfaces this so a validator-only deployment disables its mint UI
    instead of erroring at mint time.
    """
    return [
        (name, isinstance(_resolve_provider(name), ApiKeyIdentityProvider))
        for name in _settings().resolved_auth_providers()
    ]


# -- scope / route reads (delegated to the PG store) -------------------------


async def get_all_existing_scopes() -> dict[str, str]:
    """Every non-public route mapping as ``{url: scope_id}``."""
    return await access_control_store().get_all_existing_scopes()


async def get_all_route_mappings() -> dict[str, str]:
    """Every route mapping as ``{url: value}``, INCLUDING public routes whose value is the public marker.

    ``get_all_existing_scopes`` filters that marker out. This is the full, faithful set a backup
    needs so an explicit public mapping round-trips instead of silently reverting to protected on
    restore.
    """
    return await access_control_store().get_all_route_mappings()


async def get_all_existing_patterns() -> dict[str, str]:
    """Every dynamic route's ``{url: pattern}`` mapping."""
    return await access_control_store().get_all_existing_patterns()


async def get_all_existing_tokens_payload() -> list[dict[str, Any]]:
    """Every provisioned key's identity merged with its policy — an ORCHESTRATION, not a single store read.

    The identities (``user_id``/``description``) come from the active provider's
    ``list_identities`` enumeration (it owns the identity records); each is merged
    with its policy read from the PG store and carries ``orphaned: False``.
    An identity with an empty ``user_id`` is skipped; policy fields win on merge. Key
    material is never included — only the stored ``user_id``/``description`` plus policy
    fields.

    A minted policy row (one carrying the key fingerprint) whose identity record is
    gone is an ORPHAN: it is appended with ``orphaned: True`` and an empty
    ``description`` (its only home was the lost identity record), so an operator sees
    a partial-restore state rather than a silently missing key. A never-minted
    role-assigned account row (no fingerprint) is not enumerated here.

    The rows are ordered by ``user_id``, orphans among them: a provider's enumeration
    promises no order.

    Ownership rides the policy merge: the mint path dual-homes the owner claim into
    ``policy_data`` under ``OWNER_USER_ID_CLAIM`` (its management/listing home), so an
    owned key's ``owner_user_id`` surfaces here for the route layer to filter on.

    Returns ``[]`` on a validator-only deployment (no mint-capable provider in the
    chain): with no key-minting provider there are no provisioned api-keys, so the
    empty enumeration is the accurate answer rather than an error.
    """
    # No mint-capable provider means no provisioned api-keys to enumerate — the accurate
    # empty answer, so this stays clear of ``_identity_provider()`` (which raises when no
    # provider mints). The genuine mint path
    # (``api_key_lifecycle.add_user_api_key``) still raises loudly.
    if not any(mintable for _name, mintable in provider_capabilities()):
        return []
    provider = _identity_provider()
    store = access_control_store()
    identities = await provider.list_identities()
    seen: set[str] = set()
    payload: list[dict[str, Any]] = []
    for user_id, description in identities:
        if not user_id:
            continue
        seen.add(user_id)
        merged: dict[str, Any] = {"user_id": user_id, "description": description}
        policy = await store.get_policy_body(user_id)
        if policy:
            merged.update(policy)
        merged["orphaned"] = False
        payload.append(merged)
    # Minted policy rows with no matching identity record are orphans (their principal
    # is gone): surfaced flagged, description-less.
    for user_id, policy in await store.list_minted_policies():
        if user_id in seen:
            continue
        payload.append({"user_id": user_id, "description": "", **policy, "orphaned": True})
    return sorted(payload, key=lambda row: row["user_id"])


async def api_key_state(user_id: str) -> ApiKeyState:
    """The provisioning state of ``user_id`` across the policy store and identity provider.

    - ``absent`` — no policy row;
    - ``live`` — a policy row AND a live identity record;
    - ``orphaned`` — a policy row minted as an api key (it carries the key fingerprint)
      whose identity record is gone;
    - ``account`` — a policy row with no fingerprint and no identity record (a
      role-assigned account user, never minted as an api key).

    One policy read plus (only when a row exists) the provider's read of that one user's
    record; a provider fault propagates. Revoke uses its own identity-first read instead,
    so a half-finished revoke stays retriable.
    """
    store = access_control_store()
    body = await store.get_policy_body(user_id)
    if body is None:
        return "absent"
    provider = _identity_provider()
    if await provider.has_identity(user_id):
        return "live"
    if is_minted_policy(body):
        return "orphaned"
    return "account"


# -- scope / route mutations (delegated to the PG store) ---------------------


class RoutePatternError(ValueError):
    """A route's dynamic ``pattern`` is no regular expression."""


def _refuse_uncompilable(pattern: str | KeepPattern | None) -> None:
    """Raise :class:`RoutePatternError` where ``pattern`` does not compile."""
    if not isinstance(pattern, str):
        return
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        raise RoutePatternError(f"pattern '{pattern}' does not compile: {exc}") from exc


def _refuse_declared_public(scope_id: str, url: str) -> None:
    """Raise ``ValueError`` where a route public by its own declaration serves ``url``.

    Such a route answers everyone whatever its row says, so a scope mapping would read as
    protecting it while it stays open.
    """
    from tai42_skeleton.access_control.path_canon import MalformedPathError, canonicalize_path
    from tai42_skeleton.access_control.verifier import url_is_declared_public

    try:
        canonical = canonicalize_path(url)
    except MalformedPathError:
        canonical = None
    if canonical is not None and url_is_declared_public(canonical, _settings()):
        raise ValueError(
            f"{url!r} is public by its own declaration and stays open to everyone whatever scope it is "
            f"mapped to, so it cannot be mapped into scope {scope_id!r}"
        )


def checked_route(value: str, url: str, pattern: str | KeepPattern | None) -> RouteRow:
    """The row that gives ``url`` the ``value`` a route mapping holds, by every check of the writer it belongs to.

    The public marker makes it a public pin, any other value a scope's mapping; ``KEEP_PATTERN`` passes
    through as the pattern. A refused one raises ``ValueError``.
    """
    _refuse_uncompilable(pattern)
    if value == _settings().public_resource_id:
        return public_route(url, pattern)
    _refuse_declared_public(value, url)
    return scope_route(value, url, pattern)


async def place_routes(routes: Sequence[RouteRow]) -> RouteChange:
    """Write ``routes`` as one change of the route table; the policy cache is invalidated."""
    change = await access_control_store().place_routes(routes)
    await policy_version.record_policy_change()
    return change


async def add_url_to_scope(scope_id: str, url: str, pattern: str | KeepPattern | None = None) -> RouteChange:
    """Map ``url`` to ``scope_id`` (optionally with a dynamic ``pattern``); the policy cache is invalidated.

    ``KEEP_PATTERN`` as the pattern keeps the one the url's row holds.

    Mapping a url to the universal grant ``"*"`` raises ``ValueError`` with nothing written, as do a
    ``pattern`` that does not compile (:class:`RoutePatternError`) and a url a route public by its own
    declaration serves.
    """
    return await place_routes([checked_route(scope_id, url, pattern)])


async def remove_url_from_scope(url: str) -> RouteChange | None:
    """Unmap ``url``, cascading its scope out of every token policy when the scope loses its last url.

    ``None`` where the url was not mapped; else the policy cache is invalidated.
    """
    change = await access_control_store().remove_url_from_scope(url)
    if change is not None:
        await policy_version.record_policy_change()
    return change


async def remove_scope(scope_id: str) -> tuple[int, dict[str, dict[str, Any]]]:
    """Delete a scope, stripping it from every token policy and deleting its routes.

    Returns ``(deleted_count, {user_id: committed_body})``; the policy cache is invalidated
    when anything was deleted. Removing the public marker or the universal grant ``"*"``
    raises ``ValueError`` with nothing written.
    """
    deleted, affected = await access_control_store().remove_scope(scope_id)
    if deleted > 0:
        await policy_version.record_policy_change()
    return deleted, affected


async def get_public_route_pins() -> list[str]:
    """The sorted urls pinned to the public marker."""
    return await access_control_store().get_public_route_pins()


async def pin_route_public(url: str, pattern: str | KeepPattern | None = None) -> RouteChange:
    """Pin ``url`` public (optionally with a dynamic ``pattern``), re-pointing it off any prior scope.

    ``KEEP_PATTERN`` as the pattern keeps the one the url's row holds.

    The policy cache is invalidated. A url under a reserved management prefix and a ``pattern`` that
    does not compile (:class:`RoutePatternError`) raise ``ValueError`` with nothing written.
    """
    return await place_routes([checked_route(_settings().public_resource_id, url, pattern)])


async def unpin_public_route(url: str) -> bool:
    """Unpin a public ``url``. Returns ``False`` when it was not pinned public; else the policy cache is invalidated."""
    unpinned = await access_control_store().unpin_public_route(url)
    if unpinned:
        await policy_version.record_policy_change()
    return unpinned


async def get_policy_body(user_id: str) -> dict[str, Any] | None:
    """The full policy record enforcement serves for ``user_id``, or ``None``."""
    return await access_control_store().get_policy_body(user_id)


# -- principals (delegated reads) --------------------------------------------


async def list_principals() -> list[dict[str, Any]]:
    """Every principal row, ordered by creation."""
    return await access_control_store().list_principals()


async def get_principal(user_id: str) -> dict[str, Any] | None:
    """The principal row for ``user_id``, or ``None`` when none exists."""
    return await access_control_store().get_principal(user_id)


async def principal_display_name(user_id: str) -> str:
    """The display name of principal ``user_id`` as its row holds it now.

    With access control off no principal row is kept, and a principal's id is its name. A principal
    with no row raises :class:`LookupError`.
    """
    if not access_control_settings().enable:
        return user_id
    row = await access_control_store().get_principal(user_id)
    if row is None:
        raise LookupError(f"principal {user_id!r} has no principal row")
    return row["display_name"]


async def shown_principal_name(user_id: str) -> str:
    """:func:`principal_display_name`, or the id itself of a principal with no row."""
    try:
        return await principal_display_name(user_id)
    except LookupError:
        return user_id


async def principal_display_names() -> dict[str, str]:
    """Every principal's display name by id, in one read; empty with access control off, where no row is kept."""
    if not access_control_settings().enable:
        return {}
    return {row["user_id"]: row["display_name"] for row in await access_control_store().list_principals()}


async def any_added_principal_exists() -> bool:
    """Whether the deployment is initialised — the ``needs_setup`` / setup-door 409 predicate.

    It is once a principal other than the deployment's own exists.
    """
    return await access_control_store().any_added_principal_exists()


def hold_principal_condition_files(
    user_id: str, condition: TemplatedText | Mapping[str, Any] | None
) -> AbstractAsyncContextManager[None]:
    """Hold the stored files ``user_id``'s ``condition`` names through the block.

    Entering raises ``ValueError`` where a file named is no stored file or not shared with everyone.
    """
    return hold_files_shared_with_everyone([(f"principal {user_id}", condition_template_refs(condition))], ValueError)


async def write_principal_policy_held[W, T](
    transaction: AbstractAsyncContextManager[W],
    body: Callable[[W, AsyncExitStack], Awaitable[T]],
    *,
    unrefreshed: Callable[[Exception], Exception] | None = None,
) -> T:
    """One principal policy write holding the stored files it names: committed, invalidated, then released.

    ``body`` runs inside ``transaction``, given what it yields and the stack the holds of the files
    its write names are entered on, after the transaction's own lock; it answers what it wrote,
    ``None`` for nothing written. A write is invalidated (the policy version bumped) once
    ``transaction`` has committed, then the holds are released: a hold spans the commit and its
    invalidation and nothing after them. A body that raises rolls the transaction back and
    propagates, nothing invalidated; a bump that raises propagates as ``unrefreshed`` makes it of
    its error where given, else as it is. A release that raises after the commit is logged: the
    write stands and is answered.
    """
    async with AsyncExitStack() as entered:
        async with transaction as tx:
            written = await body(tx, entered)
        holds = entered.pop_all()
    try:
        if written is not None:
            try:
                await policy_version.record_policy_change()
            except Exception as exc:
                if unrefreshed is None:
                    raise
                raise unrefreshed(exc) from exc
    finally:
        try:
            await holds.aclose()
        except Exception:
            logger.exception("the files a committed policy write held were released with an error; the write stands")
    return written


async def restore_principal(
    user_id: str,
    kind: str,
    display_name: str,
    created_by: str | None,
    policy: Mapping[str, Any],
    disabled: bool,
) -> dict[str, Any]:
    """Recreate a principal from a backup in one guarded transaction: its row, its policy, its ``disabled`` flag.

    ``policy`` is written as the principal's own policy unless a policy row for ``user_id`` is
    there already, which is kept; the files a written policy's condition names are held through
    the commit and its invalidation. The flag is applied with no last-admin count, onto both
    homes. A duplicate ``user_id``, a reserved identity, a scope with no live route, a condition
    naming a stored template id the store lacks or a stored file not shared with everyone raises
    ``ValueError``, and an admin policy on the deployment's own principal raises
    :class:`~tai42_skeleton.access_control.user.DeploymentPrincipalAdminError`, each writing
    nothing; a raise after the commit propagates with everything landed. Returns the principal row.
    """

    async def write(guard: PrincipalGuard, holds: AsyncExitStack) -> dict[str, Any]:
        principal = await guard.create_principal(user_id, kind, display_name, created_by)
        if await guard.policy_body(user_id) is None:
            condition = policy.get("condition")
            await holds.enter_async_context(hold_principal_condition_files(user_id, condition))
            body = {
                "scopes": list(policy.get("scopes") or []),
                "policy_data": dict(policy.get("policy_data") or {}),
                "condition": condition,
            }
            await guard.write_policy(user_id, body)
        await guard.set_disabled(user_id, disabled)
        return principal

    return await write_principal_policy_held(access_control_store().principal_guard_txn(), write)


async def restore_policy_body(user_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
    """Write a prior policy ``body`` back as the enforced policy — the store side of a version rollback.

    Returns the restored body, or ``None`` if ``user_id`` is not provisioned (a falsy sentinel the
    route's 404 guard tests). A restored body invalidates the policy cache. A body whose condition
    names a stored template id the store lacks raises ``ValueError`` before the write, as does a
    principal's naming a stored file not shared with everyone. A principal's own row is written
    under the last-admin guard, the files its condition names held from inside the guard through
    its commit and invalidation: a body that demotes the last enabled admin principal raises
    :class:`~tai42_contract.accounts.errors.LastAdminError` with nothing written.
    """
    store = access_control_store()
    if await store.get_principal(user_id) is not None:

        async def write(guard: PrincipalGuard, holds: AsyncExitStack) -> dict[str, Any] | None:
            await holds.enter_async_context(hold_principal_condition_files(user_id, body.get("condition")))
            return await guard.restore_policy_body(user_id, body)

        return await write_principal_policy_held(store.principal_guard_txn(), write)
    await assert_templates_recorded(condition_template_refs(body.get("condition")), ValueError)
    restored = await store.restore_policy_body(user_id, body)
    if restored is not None:
        await policy_version.record_policy_change()
    return restored
