"""Roles: the versioned store view, the seeded defaults, and the LIVE apply helper.

A role is an operator-authored, versioned permission set under two layers. Layer 1 is a
KEPT base-tier jq security ceiling carried on ``condition`` (the ``/api/auth``
control-plane gate with its self-service carve-ins, the viewer read-only ceiling); Layer 2 is the editable
per-tag ACCESS LEVEL map ``grants`` (feature-group tag → ``none``/``read``/``write``).
Enforcement INTERSECTS the two with the route action-class fence, fail-closed.

Roles are LIVE: a user's enforced policy carries a role-name POINTER
(``policy_data[ROLE_POINTER_KEY]``, never the policy condition), and enforcement resolves
the role's CURRENT grant map at request time — an edit to a role changes every holder's
reach on their next request. Roles are stored under the generic
:class:`~tai42_contract.versioning.VersionedStore` as ``kind="role"`` — a view mirroring
:class:`~tai42_skeleton.access_control.policy_store.AcPolicyStore` and
:class:`~tai42_skeleton.presets.store.PresetStoreView`.

**The seeded roles carry ``"*"`` scopes and differ by their base-tier jq + grant map:**
``"*"`` is the universal scope — it covers every registered route, including one the
operator mapped to no row (the verifier's declared-protection tier resolves such a route
to ``"*"``), so a role-holder reaches the surface on a fresh deployment while a scoped key
still needs an operator row. The roles therefore need no route-table surgery and work on
any deployment; a seeded scope re-mapping of the route table would instead break every
existing scoped key. The base-tier jq carries ``.request.method``/``.request.path``.

- ``admin``: unconditional ``["*"]``, ``allow_all`` — full control including
  access-control administration. Its per-tag pass is SKIPPED at enforcement; it is
  reserved, permanent, and un-lockable.
- ``editor``: ``["*"]`` under :func:`editor_jq` (the ``/api/auth`` control-plane gate with
  self-service carve-ins), with ``write`` on every grantable feature tag — everything
  EXCEPT the admin-only fence and the access-control admin area, every route that declares
  ``self_service=True`` carved back in on the methods it serves.
- ``viewer``: ``["*"]`` under :func:`viewer_jq` (the viewer read-only ceiling), with ``read``
  on every grantable feature tag — read-only plus the state-changing self-service routes.

The base-tier jq is BUILT per deployment from the registered routes' ``self_service``
declarations (core and plugin alike), so the platform names no route in it. Seeding is
create-only: a store seeded earlier keeps its text, built from the self-service routes
registered when it was seeded; a self-service route registered since is not carved in.

No ``/api/login`` clause exists in either base-tier string: a public route resolves to the
public resource id before any jq evaluates, so a login-namespace carve-out would be dead text.

A self-service route that is ``secret``/``fenced`` (the policy-administration routes
``/api/auth/api-keys/{user_id}/policy/versions`` and ``.../policy/rollback``) is still
enforced ADMIN-ONLY by its action class: a non-admin editor/viewer is denied there
regardless of this jq, so it can never read another user's policy history nor roll an
enforced policy back to a prior version.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.access_control.models import AccessPolicy, RoleDefinition
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning import VersionedStore, VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentExistsError, DocumentNotFoundError
from tai42_contract.versioning.models import DocumentRecord, DocumentVersion

from tai42_skeleton.access_control import management, policy_version
from tai42_skeleton.access_control.path_canon import canonicalize_path
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.access_control.role_gate import role_reach, route_template_regex, served_methods
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import is_admin_policy
from tai42_skeleton.app.route_registry import GenerationView, RouteMetadata, route_registry
from tai42_skeleton.routers.paths import AUTH_API_PREFIX
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone, hold_named_files
from tai42_skeleton.template.stored_refs import condition_template_refs
from tai42_skeleton.versioning.restore_checks import register_configuration_reader

if TYPE_CHECKING:
    from tai42_skeleton.access_control.principals_mixin import PrincipalGuard

_KIND = "role"

# The reserved, permanent role name: undeletable, unrenamable, non-downgradable — its jq
# base stays ``None`` and it is ``allow_all`` (the per-tag pass skipped), so an admin can
# never be locked out of the control plane from either direction.
RESERVED_ADMIN_ROLE = "admin"

# The seeded role the deployment's own principal is created under: never an administrator.
EDITOR_ROLE = "editor"

# The policy_data key holding a user's LIVE role pointer — the role NAME whose CURRENT
# grant map governs the user, resolved per request. It is orthogonal metadata read ONLY
# for the grant lookup: it is NEVER routed through the policy condition (which would
# collide with the ``is_admin_policy`` discriminator), and an ``allow_all``/admin policy carries
# no pointer so that discriminator holds byte-for-byte.
ROLE_POINTER_KEY = "role"

# The platform-owned control-plane ceiling clause: everything OUTSIDE ``/api/auth`` (the
# control-plane boundary the seed fences, not a route; the one prefix
# :func:`~tai42_skeleton.access_control.role_gate.role_reach` reads too). Every caller self-service surface
# under it is carved back in from its route's ``self_service`` declaration (see
# :func:`_self_service_route_clauses`), so the platform names no route here — its own or a
# provider's. The admin-only mutation fence is the route action-class (enforced in code), not
# composed here.
_EDITOR_FIXED_CARVE = f"((.request.path | startswith({json.dumps(AUTH_API_PREFIX)})) | not)"

# The methods a viewer's read-only ceiling admits on any surface.
_READ_METHODS = ("GET", "HEAD", "OPTIONS")


# A self-service route: its canonical path (a templated route keeps its template) and its served methods.
SelfServiceRoute = tuple[str, frozenset[str]]


def _self_service_routes_of(routes: Iterable[RouteMetadata]) -> tuple[SelfServiceRoute, ...]:
    """Every route of ``routes`` that DECLARES itself a caller self-service surface, with its served methods.

    Sorted ``(canonical path, served methods)`` pairs for every route registered with
    ``self_service=True``, core or plugin. A templated route keeps its template; the carve-in
    matches it as one.
    """
    declared = {(canonicalize_path(meta.path), served_methods(meta)) for meta in routes if meta.self_service}
    return tuple(sorted(declared, key=lambda route: (route[0], sorted(route[1]))))


def _grantable_feature_tags_of(routes: Iterable[RouteMetadata]) -> frozenset[str]:
    """Every feature-group tag of ``routes`` carrying at least one route a role's per-tag level opens.

    A tag whose routes are all admin-only (fenced/secret, or control-plane routes the base
    tier reserves) or self-service (every role keeps them without a level) or public
    (answered without a login) never appears here.
    """
    return frozenset(tag for meta in routes if role_reach(meta) == "level" for tag in meta.tags)


# The self-service routes and the grantable tags of the committed generation — the routes the
# epoch serves — which every request-time reader takes.
_served_self_service_routes: GenerationView[tuple[SelfServiceRoute, ...]] = GenerationView(
    route_registry, _self_service_routes_of
)
_served_grantable_feature_tags: GenerationView[frozenset[str]] = GenerationView(
    route_registry, _grantable_feature_tags_of
)


def self_service_routes() -> tuple[SelfServiceRoute, ...]:
    """The self-service routes of the committed generation, derived exactly as :func:`grantable_feature_tags`."""
    return _served_self_service_routes.current()


def grantable_feature_tags() -> frozenset[str]:
    """The tags a role's per-tag level can open on the committed generation."""
    return _served_grantable_feature_tags.current()


def _self_service_clauses(self_service: Sequence[SelfServiceRoute]) -> list[str]:
    """One jq clause per distinct served-method set, admitting every self-service route serving it.

    Routes serving the same methods share one clause: those methods, and the request path
    matching one anchored alternation of the routes' paths (a concrete path literally, a
    templated one by its template). A string literal is one token whatever its length, so the
    ceiling's size grows with the number of distinct method sets, not of routes, and stays
    inside the token-free scan's allowance a runs_as bind runs over the role condition.
    """
    groups: dict[frozenset[str], list[str]] = {}
    for path, methods in self_service:
        body = route_template_regex(path).pattern[1:-1] if "{" in path else re.escape(path)
        groups.setdefault(methods, []).append(body)
    clauses = []
    for methods in sorted(groups, key=sorted):
        method_set = ",".join(json.dumps(method) for method in sorted(methods))
        alternation = json.dumps(f"^(?:{'|'.join(sorted(groups[methods]))})$")
        clauses.append(f"((.request.method | IN({method_set})) and (.request.path | test({alternation})))")
    return clauses


def _self_service_route_clauses(self_service: Sequence[SelfServiceRoute]) -> str:
    """The jq ``or``-clauses carving every declared self-service route into the ceiling.

    Each admits a route's served methods on its path (a templated route matched by its
    template). Returns ``""`` when no route declares itself self-service, leaving the ceiling
    to the platform-owned clause alone.
    """
    return "".join(f" or {clause}" for clause in _self_service_clauses(self_service))


def _viewer_write_clauses(self_service: Sequence[SelfServiceRoute]) -> str:
    """The self-service clauses whose methods include a state-changing one — a viewer's only writes.

    ``"false"`` when no self-service route serves one.
    """
    clauses = [
        clause
        for clause, methods in zip(_self_service_clauses(self_service), _method_sets(self_service), strict=True)
        if any(method not in _READ_METHODS for method in methods)
    ]
    return " or ".join(clauses) if clauses else "false"


def _method_sets(self_service: Sequence[SelfServiceRoute]) -> list[frozenset[str]]:
    """The distinct served-method sets of the self-service routes, in :func:`_self_service_clauses` order."""
    return sorted({methods for _path, methods in self_service}, key=sorted)


def _editor_jq_of(self_service: Sequence[SelfServiceRoute]) -> str:
    return f"({_EDITOR_FIXED_CARVE}{_self_service_route_clauses(self_service)})"


def _viewer_jq_of(self_service: Sequence[SelfServiceRoute]) -> str:
    read_methods = f"(.request.method | IN({','.join(json.dumps(m) for m in _READ_METHODS)}))"
    return (
        f"((({_viewer_write_clauses(self_service)}) or {read_methods}) "
        f"and ({_EDITOR_FIXED_CARVE}{_self_service_route_clauses(self_service)}))"
    )


def editor_jq() -> str:
    """The editor base-tier jq ceiling: everything outside ``/api/auth`` plus every declared self-service route."""
    return _editor_jq_of(self_service_routes())


def viewer_jq() -> str:
    """The viewer base-tier jq ceiling.

    Read-only methods OR a declared self-service route serving a state-changing method
    (first conjunct), intersected with the editor control-plane ceiling (second conjunct), so
    a viewer's state-changing calls are confined to the self-service surfaces. The admin-only
    mutation fence is the route action-class (enforced in code), not composed here.
    """
    return _viewer_jq_of(self_service_routes())


def _seeded_roles() -> list[dict[str, Any]]:
    """The default role bodies (``RoleDefinition`` dumps).

    ``editor``/``viewer`` derive their grant maps and ceilings from the generation being built —
    the routes the boot commits — so a new grantable feature area joins the default reach
    automatically; the bulk-secret reads are ``action=secret`` (fenced) so they never appear in
    any grant map.
    """
    routes = route_registry.pending_routes()
    grantable = sorted(_grantable_feature_tags_of(routes))
    self_service = _self_service_routes_of(routes)
    return [
        RoleDefinition(
            name="admin",
            description="Full control, including access-control management.",
            allow_all=True,
            grants={},
            condition=None,
        ).model_dump(),
        RoleDefinition(
            name=EDITOR_ROLE,
            description="Everything except access-control administration; may manage own API keys.",
            base_tier="editor",
            grants=dict.fromkeys(grantable, "write"),
            condition=TemplatedText(content=_editor_jq_of(self_service)),
        ).model_dump(),
        RoleDefinition(
            name="viewer",
            description="Read-only, plus login/logout and own-key management.",
            base_tier="viewer",
            grants=dict.fromkeys(grantable, "read"),
            condition=TemplatedText(content=_viewer_jq_of(self_service)),
        ).model_dump(),
    ]


class RoleStoreView:
    """Typed role view delegating to a generic :class:`VersionedStore` under ``kind="role"``.

    The body is a :class:`RoleDefinition` dump.
    """

    def __init__(self, store: VersionedStore) -> None:
        """Wrap the generic versioned ``store`` this view reads and writes roles through."""
        self._store = store

    async def seed(self, name: str, body: dict[str, Any]) -> bool:
        """Create the role only if it does not exist (idempotent create-only).

        Returns ``True`` when a new role was created, ``False`` when one already existed
        and was left untouched (an operator edit survives a re-seed).

        Concurrent-boot safe: replicas seeding the same role at once converge on ONE
        active row — the store's create ABSORBS the live-duplicate conflict rather than
        raising a unique violation, so the losing replica takes the ``False`` branch
        quietly, with no spurious duplicate-key ERROR in the server log.
        """
        try:
            await self._store.create(_KIND, name, body)
        except DocumentExistsError:
            return False
        else:
            return True

    async def create(self, name: str, body: dict[str, Any], tx: VersionedStoreTransaction | None = None) -> None:
        """Create a brand-new role.

        Raises ``DocumentExistsError`` on a name collision (the caller maps it to a loud
        409). Runs within ``tx`` when one is supplied.
        """
        await self._store.create(_KIND, name, body, tx=tx)

    async def update(self, name: str, body: dict[str, Any], tx: VersionedStoreTransaction | None = None) -> None:
        """Persist an edit as a NEW version (versioned history + rollback come free).

        Raises ``DocumentNotFoundError`` when the role does not exist (loud 404). Runs
        within ``tx`` when one is supplied.
        """
        await self._store.save_version(_KIND, name, body, tx=tx)

    async def delete(self, name: str, tx: VersionedStoreTransaction | None = None) -> None:
        """Hard-delete the active role and its version rows.

        Raises ``DocumentNotFoundError`` when the role does not exist. Runs within ``tx``
        when one is supplied.
        """
        await self._store.delete(_KIND, name, tx=tx)

    async def rename(self, name: str, new_name: str) -> DocumentRecord:
        """Re-key the role, moving its whole history untouched."""
        return await self._store.rename(_KIND, name, new_name)

    async def list_versions(self, name: str) -> list[DocumentVersion]:
        """The version history of role ``name``."""
        return await self._store.list_versions(_KIND, name)

    async def get_version(
        self, name: str, version: int, tx: VersionedStoreTransaction | None = None
    ) -> DocumentVersion:
        """The immutable body of one version.

        Runs within ``tx`` when one is supplied, so a rollback's before/after reads ride
        the transaction's connection.
        """
        return await self._store.get_version(_KIND, name, version, tx=tx)

    async def rollback(self, name: str, version: int, tx: VersionedStoreTransaction | None = None) -> DocumentRecord:
        """Restore an earlier ``version`` as a new active version. Runs within ``tx`` when supplied."""
        return await self._store.rollback(_KIND, name, version, tx=tx)

    async def get_active_body(
        self, name: str, *, tx: VersionedStoreTransaction | None = None, for_update: bool = False
    ) -> dict[str, Any]:
        """The active body of role ``name``.

        Raises ``DocumentNotFoundError`` when the role does not exist. Passed a ``tx`` the
        read rides that transaction's connection (no second pooled connection while the
        transaction is open); with ``for_update=True`` it row-locks the active role so a
        read-modify-write serializes against a concurrent edit — the lock needs the
        transaction, so ``for_update`` requires ``tx``.
        """
        return await self._store.get_active_body(_KIND, name, tx=tx, for_update=for_update)

    async def list_roles(self) -> list[dict[str, Any]]:
        """Every role's active body as a full ``RoleDefinition``-shaped dict.

        Each dict is ``{name, description, scopes, condition, base_tier, allow_all,
        grants}`` — the listing shape the roles route returns.
        """
        records = await self._store.list(_KIND)
        roles: list[dict[str, Any]] = []
        for record in records:
            body = await self._store.get_active_body(_KIND, record.name)
            body = {**body, "name": record.name}
            roles.append(body)
        return roles


def role_store() -> RoleStoreView:
    """Build the active role view over the generic versioned store."""
    from tai42_skeleton.versioning import versioned_store

    return RoleStoreView(versioned_store())


def hold_role_condition_files(
    name: str, condition: Mapping[str, Any] | None, error: Callable[[str], Exception]
) -> AbstractAsyncContextManager[None]:
    """Hold the stored files role ``name``'s ``condition`` names through the block.

    Entering raises ``error`` where a file named is no stored file or not shared with everyone.
    """
    return hold_files_shared_with_everyone([(f"role {name}", condition_template_refs(condition))], error)


def _role_configuration(record: DocumentRecord, body: dict[str, Any]) -> tuple[str, list[TemplateRef]]:
    """A restored role as a configuration: its name as a refusal prints it, and the files its ``condition`` names."""
    return f"role {record.name}", condition_template_refs(body.get("condition"))


register_configuration_reader(_KIND, _role_configuration)


@asynccontextmanager
async def role_write_transaction(
    released_after_bump: AsyncExitStack | None = None,
) -> AsyncIterator[VersionedStoreTransaction]:
    """One versioned-store transaction for a role-definition write; the policy version is bumped after commit.

    A raise inside the body rolls the transaction back and propagates before the bump, so a
    rolled-back write invalidates nothing. The bump makes every holder's next request read
    the role's committed grants. ``released_after_bump`` is closed once the transaction has
    committed and the policy version is bumped, or the bump raised: a hold the body enters on it
    spans the commit and its invalidation and nothing after them.
    """
    from tai42_skeleton.versioning import versioned_store

    async with versioned_store().transaction() as tx:
        yield tx
    try:
        await policy_version.bump_policy_version()
    finally:
        if released_after_bump is not None:
            await released_after_bump.aclose()


async def seed_default_roles() -> None:
    """Seed the default admin/editor/viewer roles, idempotent create-only.

    An operator-edited role is never overwritten by a re-seed.
    """
    store = role_store()
    for body in _seeded_roles():
        await store.seed(body["name"], body)


async def _active_role_body(role_name: str) -> dict[str, Any]:
    """Role ``role_name``'s active body; an unknown role raises ``KeyError`` (loud)."""
    try:
        return await role_store().get_active_body(role_name)
    except DocumentNotFoundError as exc:
        raise KeyError(f"unknown role: {role_name!r}") from exc


def _assignable_role(role_name: str, body: Mapping[str, Any]) -> RoleDefinition:
    """``body`` as the role an assignment copies; a non-``allow_all`` role with no condition raises ``ValueError``."""
    role = RoleDefinition(**body)
    # Fail-closed guard on the admin discriminator: a non-allow_all role MUST carry a
    # base-tier condition. A role carrying ``condition=None`` would assign a
    # condition-free ["*"] policy that ``is_admin_policy`` reads as FULL ADMIN — the role
    # pointer is orthogonal metadata the discriminator ignores. Only the reserved
    # allow_all admin role is legitimately condition-free; refuse to mint an admin-shaped
    # policy from any other role rather than silently escalate it.
    if not role.allow_all and role.condition is None:
        raise ValueError(
            f"role {role_name!r} is not allow_all yet carries no base-tier condition; assigning it would "
            "produce a condition-free ['*'] policy the admin discriminator misreads as full admin — refusing"
        )
    return role


async def _role_held_as_read(role_name: str, body: dict[str, Any], holds: AsyncExitStack) -> dict[str, Any]:
    """Role ``role_name``'s active body with the stored files its condition names held on ``holds``.

    ``body`` is the role as first read. Its files are held, then the role is read again: two
    reads that agree are the body copied, its files kept held; a role changed between them has
    its new body's files held and is read again, until two reads agree. A body naming no file
    holds nothing and is not read again.
    """
    while refs := condition_template_refs(body.get("condition")):
        async with AsyncExitStack() as hold:
            await hold.enter_async_context(hold_named_files(refs))
            again = await _active_role_body(role_name)
            if again == body:
                await holds.enter_async_context(hold.pop_all())
                return body
        body = again
    return body


async def _assign_role(
    guard: PrincipalGuard, holds: AsyncExitStack, user_id: str, role_name: str, first_read: dict[str, Any]
) -> dict[str, Any]:
    """Write role ``role_name`` as ``user_id``'s policy under ``guard``; answer the body written.

    ``first_read`` is the role as read before the guard. The stored files the role's condition
    names are held on ``holds`` and the role is read again under the hold (:func:`_role_held_as_read`);
    a minted api key's id raises ``ValueError``, a non-``allow_all`` role on the last enabled admin
    principal :class:`~tai42_contract.accounts.errors.LastAdminError`, nothing written.
    """
    role = _assignable_role(role_name, await _role_held_as_read(role_name, first_read, holds))
    existing = await guard.policy_body(user_id)
    if existing is not None and management.is_minted_policy(existing):
        # A key's own row is a credential's policy, never a principal's: assigning a role to
        # it would leave the key's fingerprint and owner on a "principal" enforced as that
        # owner's key.
        raise ValueError(f"user id {user_id!r} is an api key's id; a role is assigned to a principal, never to a key")
    policy_data = dict((existing or {}).get("policy_data") or {})
    if role.allow_all:
        policy_data.pop(ROLE_POINTER_KEY, None)
    else:
        policy_data[ROLE_POINTER_KEY] = role_name
    committed = {
        "scopes": list(role.scopes),
        "policy_data": policy_data,
        "condition": role.condition.model_dump() if role.condition is not None else None,
    }
    await guard.refuse_if_last_admin(user_id, committed)
    await guard.write_policy(user_id, committed)
    return committed


async def apply_role(user_id: str, role_name: str) -> None:
    """Assign role ``role_name`` to ``user_id``'s ENFORCED policy (LIVE semantics), last-admin guarded.

    Writes the ``scopes`` + the role's ``condition`` (overwritten whole, so a
    re-assignment never strands a prior role's condition) AND the role-name POINTER
    merged into the user's existing ``policy_data`` — preserving the disabled marker and key
    ownership. It does NOT freeze a grant-map COPY: enforcement resolves the role's
    CURRENT grants through the pointer, so a later role edit retro-applies.

    An ``allow_all``/admin role carries NO pointer (its per-tag pass is skipped, and the
    absent pointer keeps the ``is_admin_policy`` discriminator intact) — a stale pointer
    from a prior non-admin role is dropped on the admin assignment.

    Runs in one advisory-locked guard transaction: the stored files the role's condition
    names are held from inside the guard through the commit and its policy-version bump,
    and the role is read again under the hold, the copy being a body two reads agree on;
    the policy row is read ``FOR UPDATE``, a non-``allow_all`` role on the last enabled admin
    principal raises :class:`~tai42_contract.accounts.errors.LastAdminError` with nothing
    written, and the row is written (created when absent, so the bootstrap owner and every
    admin-created or invited user never stay on the empty ``AccessPolicy()`` default). The
    policy's version history is written after the holds are released. Raises ``KeyError`` on an
    unknown role (loud), and ``ValueError`` when ``user_id`` is a minted api key's id (a role
    belongs to a principal).
    """
    first_read = await _active_role_body(role_name)
    _assignable_role(role_name, first_read)

    async def write(guard: PrincipalGuard, holds: AsyncExitStack) -> dict[str, Any]:
        return await _assign_role(guard, holds, user_id, role_name, first_read)

    committed = await management.write_principal_policy_held(access_control_store().principal_guard_txn(), write)
    await ac_policy_store().write(user_id, committed)


async def principal_roles(user_ids: Sequence[str]) -> dict[str, str | None]:
    """The role each principal holds, read in one query.

    :data:`RESERVED_ADMIN_ROLE` when its own policy is admin-shaped, else its role pointer,
    else ``None`` (a policy not written from a role template). A user id with no principal
    is absent from the result.
    """
    policies = await access_control_store().principal_policies(user_ids)
    result: dict[str, str | None] = {}
    for user_id, body in policies.items():
        if is_admin_policy(AccessPolicy(**body), None):
            result[user_id] = RESERVED_ADMIN_ROLE
            continue
        pointer = body["policy_data"].get(ROLE_POINTER_KEY)
        result[user_id] = pointer if isinstance(pointer, str) and pointer else None
    return result


async def create_under_role[P: (dict[str, Any], dict[str, Any] | None)](
    user_id: str, role: str, create: Callable[[PrincipalGuard], Awaitable[P]]
) -> P:
    """Insert ``user_id``'s principal row with ``create`` and apply ``role`` in one guarded transaction.

    The role is read and refused as :func:`apply_role` refuses it before any write; a raise inside
    the transaction rolls both back. ``create`` answers ``None`` when there is nothing to create:
    then nothing is written and ``None`` is returned. A raise after the commit — the hold's
    release, the version bump, the version-history write — propagates with both landed. Returns
    the created row.
    """
    first_read = await _active_role_body(role)
    _assignable_role(role, first_read)

    async def write(guard: PrincipalGuard, holds: AsyncExitStack) -> tuple[P, dict[str, Any]] | None:
        principal = await create(guard)
        if principal is None:
            return None
        return principal, await _assign_role(guard, holds, user_id, role, first_read)

    written = await management.write_principal_policy_held(access_control_store().principal_guard_txn(), write)
    if written is None:
        return cast(P, None)
    principal, committed = written
    await ac_policy_store().write(user_id, committed)
    return principal
