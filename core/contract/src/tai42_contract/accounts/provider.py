"""The accounts provider contract: user accounts, login flows, sessions."""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel

from tai42_contract.access_control.identity import IdentityProvider
from tai42_contract.access_control.models import AddedPrincipalKind
from tai42_contract.accounts.models import (
    LoginAttachment,
    LoginCredential,
    LoginMethod,
    MemberAction,
    MemberEntry,
    MemberListing,
    OwnedChoice,
    SessionRevocation,
)


@runtime_checkable
class AccountsAdminServices(Protocol):
    """Application-side policy services an accounts provider may invoke.

    Implemented by the application and INJECTED via
    ``AccountsProviderSettings.admin`` — accounts plugins never import the
    application package, so this Protocol is the only way plugin code can
    create a principal, apply a role template, remove a principal's policy,
    or flip the disabled marker. Every method mutates application-owned
    principal and policy state; the plugin never touches that state directly.
    """

    async def create_principal(
        self,
        user_id: str,
        *,
        kind: AddedPrincipalKind,
        display_name: str,
        created_by: str | None,
        role: str,
    ) -> None:
        """Create the principal row and apply its role.

        A ``human`` principal authenticates through an accounts provider; a
        ``service`` principal holds keys only. ``created_by`` is the principal
        id that created this one, or ``None`` for the setup door. Raises loudly
        if the principal already exists or the role is unknown. Raises
        :class:`~tai42_contract.errors.CompletionOwedError` after the principal and its role landed
        where what the platform still owes of it failed — its enforcement refresh or its policy's
        version-history write.
        """
        ...

    async def apply_role(self, user_id: str, role: str) -> None:
        """Copy the named role template into the principal's enforced policy.

        Guarded: raises :class:`~tai42_contract.accounts.errors.LastAdminError` (nothing
        written) when the principal is the last enabled admin and ``role`` is not an
        allow-all role. Raises ``KeyError`` on an unknown role. Raises
        :class:`~tai42_contract.errors.CompletionOwedError` after the role landed where what the
        platform still owes of it failed — its enforcement refresh or its policy's version-history
        write.
        """
        ...

    async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
        """Delete the principal's enforced policy and row (and revoke keys it owned).

        ``owned`` is the caller's one choice over everything the principal owns: ``keep`` passes it
        to the administrator, ``delete`` removes it. ``None`` says the caller made no choice, which
        stands only for a principal owning no team thing and no shared connection.

        Guarded: raises :class:`~tai42_contract.accounts.errors.LastAdminError` (nothing
        written) when the principal is the last enabled admin, and
        :class:`~tai42_contract.accounts.errors.PrincipalEndRefusedError` (nothing written) when
        it holds things nobody can receive, or owns things the choice decides and ``owned`` is
        ``None``. Raises ``KeyError`` when the principal or its policy is absent. Raises
        :class:`~tai42_contract.errors.CompletionOwedError` after the removal landed where what the
        platform still owes of it failed — its owned keys' revocation, its enforcement refresh, a
        step of its end or a reader's notification; a provider with steps of its own after the call
        runs them on it and raises it again.
        """
        ...

    async def refuse_removals(self, user_ids: Collection[str], owned: OwnedChoice | None) -> None:
        """Raise what :meth:`remove_policy` would refuse of removing ``user_ids`` together; nothing is written.

        ``owned`` is the caller's one choice over everything they own. The principals are judged as one
        removal: :class:`~tai42_contract.accounts.errors.LastAdminError` when no enabled admin would be left
        once all are gone, and :class:`~tai42_contract.accounts.errors.PrincipalEndRefusedError` for each of
        its reasons, an administrator among them receiving nothing of the others'. An id with no principal
        has nothing to refuse. A provider of several principals a person asks it before its first write, and
        removes the acting principal last.
        """
        ...

    async def set_user_disabled(
        self, user_id: str, disabled: bool, *, credential_write: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Set/clear the disabled marker on the principal.

        Guarded for ``disabled=True``: raises
        :class:`~tai42_contract.accounts.errors.LastAdminError` (nothing written) when the
        principal is the last enabled admin, and
        :class:`~tai42_contract.accounts.errors.PrincipalEndRefusedError` (nothing written) when
        it holds things nobody can receive. Raises ``KeyError`` when no principal exists. Raises
        :class:`~tai42_contract.errors.CompletionOwedError` after the change landed where what the
        platform still owes of it failed — its enforcement refresh, its policy's version-history
        write, a step of its end or a reader's notification; a provider with steps of its own after
        the call runs them on it and raises it again.

        ``credential_write``, where given, is the provider's write of its own credential's disabled
        state. It is awaited under the principal guard after the principal's change is written and
        before that change commits, so the credential's state follows the principal's in the order
        the guard gives concurrent acts on the principal; its raise rolls the principal's change
        back (nothing written) and propagates.
        """
        ...

    async def principal_roles(self, user_ids: Sequence[str]) -> Mapping[str, str | None]:
        """The role each principal holds.

        The reserved admin role name when its own policy is admin-shaped, else its role
        pointer, else ``None`` (a policy not written from a role template). A user id with no
        principal is absent from the mapping.
        """
        ...

    async def role_exists(self, role: str) -> bool:
        """Whether ``role`` names a platform role: ``False`` for one a principal's create refuses as unknown."""
        ...

    def acting_principal(self) -> str | None:
        """The principal acting now, whom a provider names as the creator of what it creates.

        A key acts as its owner, an account as itself; ``None`` where nobody acts.
        """
        ...

    async def remove_person_limits(self, person: str) -> None:
        """Delete the per-person settings override kept for ``person``, the member id the provider gives.

        Called wherever the provider removes a person, so no override outlives its person. A person
        with no override: nothing to delete, nothing done.
        """
        ...


@runtime_checkable
class AccountsProviderSettings(Protocol):
    """Settings shape handed to an accounts-provider factory.

    ``admin`` is typed loosely (``Any``) because the contract cannot name the
    application's ``AccountsAdminServices`` implementation class; it carries that
    implementation. A provider reads its OWN backing-store handles and key
    namespaces from its own settings, never off this object, so the contract names
    no store-specific field here.
    """

    admin: Any


class AccountsProvider(IdentityProvider):
    """A user-accounts provider: login methods plus session-token validation.

    An accounts provider owns human accounts and the login flows that mint
    session tokens for them. It IS an identity provider: the session tokens
    it mints are validated through the inherited ``validate_token`` — the
    same seam every credential passes through — so installing an accounts
    provider never adds a second enforcement pathway.

    Session tokens are opaque strings minted and stored by the provider; the
    contract never parses token contents. The kit's
    ``tai42_kit.accounts.sessions`` holds the shared token identity — the
    prefix that sets them apart from ``sk-`` API keys, the mint, and the
    at-rest hash. Storage and lifetime are provider-owned.

    Login/lifecycle HTTP routes (submit endpoints, redirect flows) are
    shipped by the provider plugin as ordinary router modules; the contract
    carries only the metadata that lets a generic login screen render them.
    """

    @abstractmethod
    def login_methods(self) -> list[LoginMethod]:
        """Declare the login methods this provider offers.

        Called by the application's public login-methods aggregator. Must be
        cheap and side-effect free: this is static, config-derived metadata,
        not I/O (sync by contract, like ``readiness_targets``).
        """
        ...

    @abstractmethod
    def display_name(self) -> str:
        """The human-readable name of this provider.

        Shown wherever the platform must tell this provider's accounts and actions apart from
        another provider's (the Members page labels each page-level action with it). One
        non-empty line; static, config-derived metadata, cheap and side-effect free (sync by
        contract, like ``login_methods``). A provider fronting several external identity
        providers names the one its actions act through.
        """
        ...

    @abstractmethod
    async def list_members(self) -> MemberListing:
        """List the people this provider owns and the invitations it holds.

        Called by the application's Members aggregator, which concatenates one
        :class:`~tai42_contract.accounts.models.MemberListing` per registered accounts
        provider into a single deployment-wide view. Each person is a
        :class:`~tai42_contract.accounts.models.MemberEntry` and each outstanding
        invitation an :class:`~tai42_contract.accounts.models.InviteEntry`; how a
        provider partitions its accounts between the two lists is its own concern. Reads
        the provider's own store, so this is I/O (async). Backend errors raise (the
        aggregate fails loudly rather than dropping a provider's accounts silently).
        """
        ...

    @abstractmethod
    async def member_of(self, principal_id: str) -> MemberEntry | None:
        """The person this provider owns who holds the principal ``principal_id``, or ``None``.

        The answer is a member row for that person: its ``id`` is the person's key, the ``id``
        :meth:`list_members` gives the person, and its ``principal_ids`` every principal the
        person holds. ``None`` when the provider owns no person holding the principal. Reads the
        provider's own store (async); a backend error raises, never a silent ``None``.
        """
        ...

    @abstractmethod
    def member_actions(self) -> list[MemberAction]:
        """Declare this provider's member-admin actions.

        Static, config-derived metadata, side-effect free (sync by contract, like
        ``login_methods``). Each :class:`~tai42_contract.accounts.models.MemberAction`
        names the action's own id, its label (by template id), where it renders, whether
        it is destructive, and its input/result models. WHICH of these apply to a given
        row is a separate, state-dependent decision reported per row by ``list_members``
        (see :attr:`~tai42_contract.accounts.models.MemberEntry.actions`). A provider with
        no actions returns ``[]``.
        """
        ...

    @abstractmethod
    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        """Perform the action named by this provider's own ``action_id``.

        ``target`` is the provider's stable id of the member/invite row the action acts on
        (``None`` for a page-scoped action). ``payload`` is the already-validated instance
        of the action's declared ``input_model``. Returns an instance of the action's
        declared ``result_model``, which the platform carries opaquely (it reads no field
        of it). A correctable failure is raised as a member-action error from
        :mod:`tai42_contract.accounts.errors` — :class:`~tai42_contract.accounts.errors.MemberActionError`
        for a rejected input, :class:`~tai42_contract.accounts.errors.MemberActionNotFoundError`
        for an unknown target, :class:`~tai42_contract.accounts.errors.MemberActionConflictError`
        for a state conflict, :class:`~tai42_contract.accounts.errors.MemberActionBadRequestError`
        for a malformed request — so the invoke operation maps it to the matching status
        without the provider importing the application package.
        """
        ...

    @abstractmethod
    async def revoke_session(self, token: str) -> SessionRevocation | None:
        """Revoke the session behind ``token`` if it is this provider's.

        Returns a :class:`~tai42_contract.accounts.models.SessionRevocation` when a session was
        found and revoked (its ``end_session_url`` names where the browser goes next, or ``None``);
        ``None`` when the token is not this provider's (wrong prefix, unknown). The application's
        single logout route dispatches across ALL registered accounts providers, so implementations
        answer ``None`` for foreign tokens instead of raising. Backend errors still raise (fail closed).
        """
        ...


class LoginOwningProvider(AccountsProvider):
    """An accounts provider that keeps a login record for principals.

    A provider mixes this in when it keeps its own record of a principal's login — a record
    that must never outlive the principal. The principals door asks every registered owning
    provider :meth:`has_login` before it DELETES a principal: a principal some provider claims
    is removed through that provider's member actions, which remove the principal and the
    record together, never through the principals door.
    """

    @abstractmethod
    async def has_login(self, user_id: str) -> bool:
        """Whether this provider keeps a login record for the principal ``user_id``.

        The principals door reads this before a delete: a ``True`` means the provider's
        member actions remove the principal; a ``False`` means the provider keeps nothing for
        it (a service principal, a principal provisioned by hand, the keys-only owner), and
        the principals door removes it directly. A backend error raises (fail closed), never a
        silent ``False``.
        """
        ...


class LoginAttachingProvider(LoginOwningProvider):
    """An accounts provider that holds an interactive credential it can set for a principal.

    A provider mixes this in when it owns an interactive credential it can attach to a
    principal (a password, or a one-time invite link). The setup door and the login-methods
    door ``isinstance``-check for it: a provider whose login lives at an external issuer
    does not implement it, and the caller reports the login as not attached.

    The credential's own disabled state lives with the provider, so the principals door also
    routes a DISABLE of a principal it claims (:meth:`~LoginOwningProvider.has_login`) to the
    provider's member actions, never the principals door.
    """

    @abstractmethod
    async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
        """Attach ``credential`` to the existing principal ``user_id``.

        A :class:`~tai42_contract.accounts.models.PasswordCredential` sets the
        password now; an :class:`~tai42_contract.accounts.models.InviteCredential`
        mints a one-time link returned on the :class:`~tai42_contract.accounts.models.LoginAttachment`.
        A correctable-input failure (a too-short password) raises
        :class:`~tai42_contract.accounts.errors.LoginAttachError`; a login already
        existing for the principal or a taken email raises
        :class:`~tai42_contract.accounts.errors.LoginConflictError`. The state is
        unchanged on either, so the caller surfaces the failure and stays retriable.
        """
        ...


__all__ = [
    "AccountsAdminServices",
    "AccountsProvider",
    "AccountsProviderSettings",
    "LoginAttachingProvider",
    "LoginOwningProvider",
]
