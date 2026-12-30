"""The admin-only principal-management operations.

A principal is the unit of identity and authority every credential belongs to. These
doors create/list/update/delete, and read what a delete would do to, the ``human`` and ``service``
principals an operator manages: ``GET/POST /api/auth/principals``, ``PUT/DELETE
/api/auth/principals/{user_id}`` and ``GET /api/auth/principals/{user_id}/end``. They live under
``/api/auth`` (the control-plane gate admin-gates them); the op-level ``require_admin`` is defense
in depth. With access control off they, like every other rule, allow: there is no principal to
classify and the surface is already reachable.

Who may DELETE a principal is decided by ownership of its login record; who may DISABLE it by
ownership of its interactive credential — never by its kind. A DELETE first asks every
registered login-owning accounts provider whether it keeps a login record for the principal;
a ``disabled`` change asks every login-attaching provider (one that holds the credential and
its disabled state). If one claims the principal, the change is refused with a 409 naming that
provider's member actions on the Members page, which remove the principal and the record
together (or disable it with the credential). A human whose login record a provider keeps but
whose credential lives elsewhere (an OIDC login attached by its provider) is disabled here and
deleted through that provider's member actions; a principal no provider claims — a ``service``
principal, a hand-provisioned OIDC human, the keys-only owner — is disabled and deleted here.
Both doors hold the one last-admin guard, which refuses to strand the deployment with no
enabled admin principal, answered with the guard's own text. A display-name edit and a role
change are accepted for any kind, a role change through the one role assignment every door uses.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from secrets import token_urlsafe
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator
from tai42_contract.access_control.models import AddedPrincipalKind, ListedPrincipal, Principal
from tai42_contract.accounts import LoginAttachingProvider, LoginOwningProvider, OwnedChoice
from tai42_contract.accounts.errors import LastAdminError, PrincipalEndRefusedError
from tai42_contract.errors import CompletionOwedError
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.access_control import management, principal_lifecycle, roles
from tai42_skeleton.access_control.path_canon import MalformedPathError, canonicalize_path
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import DeploymentPrincipalAdminError, DeploymentPrincipalRemovalError
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationRejectedError,
    operation,
)
from tai42_skeleton.operations._authority import require_admin, resolve_caller
from tai42_skeleton.operations.accounts_providers import active_accounts_providers


def _is_one_path_segment(value: str) -> bool:
    """Whether ``value``, percent-encoded, reaches a route as the one path segment it was sent as.

    It is read with a segment after it: a ``.`` ending the path is kept, one before another segment is dropped.
    """
    try:
        canonical = canonicalize_path(f"/{quote(value, safe='')}/end")
    except MalformedPathError:
        return False
    return "/" not in value and canonical != "/end"


class PrincipalCreate(BaseModel):
    """The create-principal request body.

    ``user_id`` is optional — the door mints one when absent — and is one the principal's own
    routes, whose path carries it as one segment, can address. ``kind`` is ``human`` or
    ``service``; ``role`` names the role template applied to the principal's policy.
    """

    user_id: str | None = None
    kind: AddedPrincipalKind
    display_name: str = Field(min_length=1)
    role: str = Field(min_length=1)

    @field_validator("user_id")
    @classmethod
    def _addressable(cls, value: str | None) -> str | None:
        if value and not _is_one_path_segment(value):
            raise ValueError("a principal's id cannot be '.' or '..' or hold '/', '\\' or a control character")
        return value


class PrincipalUpdate(BaseModel):
    """The update-principal request body: display name, disabled and role, each omit-means-keep.

    ``role`` names a role the principal's policy is written from.
    """

    display_name: str | None = Field(default=None, min_length=1)
    disabled: bool | None = None
    role: str | None = Field(default=None, min_length=1)


class PrincipalListing(RootModel[list[ListedPrincipal]]):
    """Every principal the operator manages, each with the role it holds."""


class PrincipalDelete(BaseModel):
    """The delete-principal request body: what becomes of the team things and shared connections the principal owns.

    ``keep`` passes each to the administrator deleting it, ``delete`` removes each. A principal that
    owns none needs none.
    """

    model_config = ConfigDict(extra="forbid")

    owned: OwnedChoice | None = None


class OwnedNames(BaseModel):
    """The names of one kind's things a principal owns, with the kind's key and its many-form noun."""

    kind: str
    noun: str
    names: list[str]


class UsedThing(BaseModel):
    """One thing of a principal's, by its kind's key and one-form noun and its name, with others' holders of it."""

    kind: str
    noun: str
    name: str
    holders: list[ReferenceHolder]


class PrincipalEndView(BaseModel):
    """What deleting a principal would do: the things its choice decides, and what others use of what goes."""

    owns: list[OwnedNames]
    used_by_others: list[UsedThing]


class PrincipalDeleted(BaseModel):
    """Acknowledges a principal deletion."""

    user_id: str
    deleted: bool


def _login_owning_providers() -> list[tuple[str, LoginOwningProvider]]:
    """The live accounts providers that keep login records — the ones asked before a DELETE."""
    return [(name, p) for name, p in active_accounts_providers() if isinstance(p, LoginOwningProvider)]


def _login_attaching_providers() -> list[tuple[str, LoginAttachingProvider]]:
    """The live accounts providers that hold an interactive credential — the ones asked before a DISABLE."""
    return [(name, p) for name, p in active_accounts_providers() if isinstance(p, LoginAttachingProvider)]


async def _refuse_if_claimed(
    user_id: str, providers: Sequence[tuple[str, LoginOwningProvider]], *, change: str
) -> None:
    """Refuse (409) when one of ``providers`` claims this principal's login.

    ``change`` is the instruction for the owner's door (``"remove it"``, ``"disable or enable
    it"``). A provider store error propagates (fail closed), never a silent pass.
    """
    for name, provider in providers:
        if await provider.has_login(user_id):
            raise ConflictError(
                f"principal {user_id!r} is managed through the {name!r} accounts provider that owns its login; "
                f"{change} through that provider's member actions on the Members page, not through this door"
            )


@contextmanager
def _guarded_act_refusals_answered(user_id: str) -> Iterator[None]:
    """Answer a guarded act's refusals on ``user_id`` as 409 with the guard's own text, a missing principal as 404."""
    try:
        yield
    except (
        LastAdminError,
        PrincipalEndRefusedError,
        DeploymentPrincipalRemovalError,
        DeploymentPrincipalAdminError,
    ) as exc:
        raise ConflictError(str(exc)) from exc
    except KeyError as exc:
        raise NotFoundError(f"principal not found: {user_id!r}") from exc


async def _write_display_name(user_id: str, display_name: str | None) -> None:
    """Write ``user_id``'s display name where one is given."""
    if display_name is not None:
        await access_control_store().update_principal_display_name(user_id, display_name)


async def _write_role(user_id: str, role: str, *, disabled_too: bool) -> None:
    """Give ``user_id`` role ``role`` through the one role assignment, its refusals answered.

    An unknown role is a 400; the guard's refusals as :func:`_guarded_act_refusals_answered`
    answers them, nothing written. A failed post-commit step raises its completion-owed error
    naming the role given and, where the request carries ``disabled`` too, that the disabled
    state was left as it was.
    """
    change = f"given the role {role}"
    if disabled_too:
        change += ", its disabled state left as it was"
    with _guarded_act_refusals_answered(user_id):
        try:
            await roles.apply_role(user_id, role, change=change)
        except KeyError as exc:
            raise BadRequestError(f"unknown role: {role!r}") from exc


@operation(summary="List principals", tags=["access-control"], errors=[ForbiddenError], response_model=PrincipalListing)
async def list_principals() -> PrincipalListing:
    """Every principal with the role it holds, read in one ``principal_roles`` query (admin only).

    A principal removed between the two reads is gone and has no row.
    """
    caller = await resolve_caller()
    require_admin(caller)
    rows = await management.list_principals()
    role_by_principal = await roles.principal_roles([row["user_id"] for row in rows])
    return PrincipalListing.model_validate(
        [{**row, "role": role} for row, role in roles.rows_with_roles(rows, role_by_principal)]
    )


@operation(
    summary="Create a principal",
    tags=["access-control"],
    authority_changing=True,
    errors=[BadRequestError, CompletionOwedError, ConflictError, ForbiddenError],
    request_model=PrincipalCreate,
    response_model=Principal,
)
async def create_principal(user_id: str | None, kind: AddedPrincipalKind, display_name: str, role: str) -> Principal:
    """Create a ``human`` or ``service`` principal and apply its role (admin only).

    The door mints a ``user_id`` when absent. A duplicate id, the deployment's own id, and an id in the
    platform's reserved ``system:`` namespace are a 409, and so is the id of a removed principal whose end
    is not yet complete; an unknown role is a 400. ``created_by`` records the administrator who created it,
    a key's owner where a key made the call. A create that landed whose completion is owed answers
    503 with the principal standing.
    """
    caller = await resolve_caller()
    require_admin(caller)
    resolved_id = user_id or f"usr-{token_urlsafe(8)}"
    try:
        created = await principal_lifecycle.create_principal(
            resolved_id, kind=kind, display_name=display_name, created_by=caller.principal, role=role
        )
    except ValueError as exc:
        raise ConflictError(str(exc)) from exc
    except KeyError as exc:
        raise BadRequestError(f"unknown role: {role!r}") from exc
    return Principal.model_validate(created)


@operation(
    summary="Update a principal",
    tags=["access-control"],
    authority_changing=True,
    errors=[
        BadRequestError,
        CompletionOwedError,
        ConflictError,
        ForbiddenError,
        NotFoundError,
    ],
    request_model=PrincipalUpdate,
    response_model=Principal,
)
async def update_principal(
    user_id: str, display_name: str | None = None, disabled: bool | None = None, role: str | None = None
) -> Principal:
    """Update a principal's display name, disabled state and role (admin only).

    Each field is omit-means-keep. Every refusal that needs no guard comes before the first
    write: none of the three fields is a 400, and a ``disabled`` change is refused (409) when a
    login-attaching accounts provider holds the principal's credential — its disabled state lives
    with that provider and changes through its member actions on the Members page (a principal
    whose login record a provider keeps without holding its credential is disabled here). Then
    ``role`` and ``disabled`` are each one guarded write, ``role`` first: the role through the one
    role assignment every door uses, for a principal of any kind (an unknown role a 400), the
    disabled state through the guarded disabled writer. The guards' refusals are 409s with their
    own text, nothing of that write written: the last enabled admin principal demoted or disabled,
    the deployment's own principal made an admin, an end that holds things nobody can receive. Then
    the display name, accepted for any kind. A change that landed whose completion is owed — its
    enforcement refresh, its policy's version-history write, a disable's end step or notification —
    answers 503 after the display name is written, the error naming what landed and what is owed; a
    role write's ends the request there, ``disabled`` not written. What stands then, and what
    finishes it, each kind of :class:`~tai42_contract.errors.CompletionOwedError` states. Returns
    the updated principal; a missing principal is a 404.
    """
    caller = await resolve_caller()
    require_admin(caller)
    if display_name is None and disabled is None and role is None:
        raise BadRequestError("nothing to change: provide 'display_name', 'disabled' and/or 'role'")
    store = access_control_store()
    principal = await store.get_principal(user_id)
    if principal is None:
        raise NotFoundError(f"principal not found: {user_id!r}")
    if disabled is not None:
        await _refuse_if_claimed(user_id, _login_attaching_providers(), change="disable or enable it")
    try:
        if role is not None:
            await _write_role(user_id, role, disabled_too=disabled is not None)
        if disabled is not None:
            with _guarded_act_refusals_answered(user_id):
                await principal_lifecycle.set_principal_disabled(user_id, disabled)
    except CompletionOwedError:
        await _write_display_name(user_id, display_name)
        raise
    await _write_display_name(user_id, display_name)
    updated = await store.get_principal(user_id)
    if updated is None:
        raise NotFoundError(f"principal not found: {user_id!r}")
    return Principal.model_validate(updated)


@operation(
    summary="Read what deleting a principal would do",
    tags=["access-control"],
    errors=[ForbiddenError, NotFoundError],
    response_model=PrincipalEndView,
)
async def read_principal_end(user_id: str) -> PrincipalEndView:
    """What a principal owns that its removal asks to keep or delete, and what others use of it (admin only).

    ``owns`` lists its team things and shared connections by kind; where it is empty the removal
    asks no choice. ``used_by_others`` names each thing the removal would take, where the choice is
    to delete, that something of another's names: a holder the caller may read as it is, the others
    of one kind as a count. A missing principal is a 404.
    """
    caller = await resolve_caller()
    require_admin(caller)
    if await access_control_store().get_principal(user_id) is None:
        raise NotFoundError(f"principal not found: {user_id!r}")
    # The end's modules read the ownership registry off the app, whose server imports this module.
    from tai42_skeleton.ownership import principal_end

    reading = await principal_end.read_principal_end(user_id)
    return PrincipalEndView(
        owns=[OwnedNames(kind=group.kind, noun=group.noun, names=group.names) for group in reading.owns],
        used_by_others=[
            UsedThing(kind=thing.kind, noun=thing.noun, name=thing.name, holders=thing.holders)
            for thing in reading.used_by_others
        ],
    )


@operation(
    summary="Delete a principal",
    tags=["access-control"],
    authority_changing=True,
    destructive=True,
    errors=[
        CompletionOwedError,
        ConflictError,
        ForbiddenError,
        NotFoundError,
        ValidationRejectedError,
    ],
    request_model=PrincipalDelete,
    response_model=PrincipalDeleted,
)
async def delete_principal(user_id: str, owned: OwnedChoice | None = None) -> dict[str, Any]:
    """Delete a principal, revoking every key it owns plus its policy row (admin only).

    ``owned`` says what becomes of the team things and shared connections it owns: ``keep`` passes
    each to the caller, ``delete`` removes each. With none, a principal that owns any is refused (409).

    Refused (409) when a login-owning accounts provider keeps a login record for the principal
    — that provider's member actions on the Members page remove the principal and the record
    together. A principal no provider claims
    (service, hand-provisioned OIDC human, keys-only owner) is deleted here; deleting the last
    enabled admin principal is refused (409) by the last-admin guard, and so is an end that holds
    things nobody can receive, and so is the deployment's own principal, the identity the stdio
    transport serves as. A removal that landed whose completion is owed — its enforcement
    refresh, its owned keys' revocation, its end's step or notification — answers 503 with the
    principal removed, the error naming what landed and what is owed; what stands then, and what
    finishes it, each kind of :class:`~tai42_contract.errors.CompletionOwedError` states. A missing
    principal is a 404. A ``human`` principal no provider claims is its own person: its per-person
    settings override goes with it.
    """
    caller = await resolve_caller()
    require_admin(caller)
    store = access_control_store()
    principal = await store.get_principal(user_id)
    if principal is None:
        raise NotFoundError(f"principal not found: {user_id!r}")
    await _refuse_if_claimed(user_id, _login_owning_providers(), change="remove it")
    with _guarded_act_refusals_answered(user_id):
        await principal_lifecycle.delete_principal(user_id, owned, person=user_id)
    return {"user_id": user_id, "deleted": True}
