"""Tests for the ``AccountsProvider`` ABC and the ``AccountsAdminServices`` /
``AccountsProviderSettings`` Protocols."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Literal

import pytest
from pydantic import BaseModel

from tai42_contract.access_control.identity import AuthIdentity
from tai42_contract.accounts.errors import (
    MemberActionBadRequestError,
    MemberActionConflictError,
    MemberActionError,
    MemberActionNotFoundError,
)
from tai42_contract.accounts.models import (
    FormField,
    FormMethod,
    InviteCredential,
    LoginAttachment,
    LoginCredential,
    LoginMethod,
    MemberAction,
    MemberEntry,
    MemberListing,
    OwnedChoice,
    PasswordCredential,
    SessionRevocation,
)
from tai42_contract.accounts.provider import (
    AccountsAdminServices,
    AccountsProvider,
    AccountsProviderSettings,
    LoginAttachingProvider,
    LoginOwningProvider,
)
from tai42_contract.errors import ErrorKind, error_kind


class _FakeAccounts(AccountsProvider):
    def __init__(self, settings: object | None = None) -> None:
        self._settings = settings

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return AuthIdentity(user_id="u1", claims={}) if token == "tai-sess-ok" else None

    def login_methods(self) -> list[LoginMethod]:
        return [
            FormMethod(
                id="password",
                title="Sign in",
                fields=[FormField(name="email", label="Email")],
                submit_path="/api/login/password",
            )
        ]

    def display_name(self) -> str:
        return "Alpha"

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    def member_actions(self) -> list[MemberAction]:
        return []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        raise ValueError(f"no member action {action_id!r}")

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return SessionRevocation() if token == "tai-sess-ok" else None


# -- AccountsProvider ABC ------------------------------------------------------


def test_abstract_provider_cannot_instantiate_directly():
    assert AccountsProvider.__abstractmethods__
    with pytest.raises(TypeError):
        AccountsProvider()  # pyright: ignore[reportAbstractUsage]


class _MissingLoginMethods(AccountsProvider):
    def display_name(self) -> str:
        return "Alpha"

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None


class _MissingRevokeSession(AccountsProvider):
    def display_name(self) -> str:
        return "Alpha"

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None


class _MissingValidateToken(AccountsProvider):
    def display_name(self) -> str:
        return "Alpha"

    def login_methods(self) -> list[LoginMethod]:
        return []

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None


class _MissingListMembers(AccountsProvider):
    def display_name(self) -> str:
        return "Alpha"

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None

    def member_actions(self) -> list[MemberAction]:
        return []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        raise ValueError(action_id)


class _MissingMemberActions(AccountsProvider):
    def display_name(self) -> str:
        return "Alpha"

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        raise ValueError(action_id)


class _MissingInvokeMemberAction(AccountsProvider):
    def display_name(self) -> str:
        return "Alpha"

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None

    def member_actions(self) -> list[MemberAction]:
        return []


class _MissingMemberOf(AccountsProvider):
    def display_name(self) -> str:
        return "Alpha"

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    def member_actions(self) -> list[MemberAction]:
        return []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        raise ValueError(action_id)

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None


class _MissingDisplayName(AccountsProvider):
    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    def member_actions(self) -> list[MemberAction]:
        return []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        raise ValueError(action_id)

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None


@pytest.mark.parametrize(
    "cls",
    [
        _MissingLoginMethods,
        _MissingRevokeSession,
        _MissingValidateToken,
        _MissingListMembers,
        _MissingMemberOf,
        _MissingMemberActions,
        _MissingInvokeMemberAction,
        _MissingDisplayName,
    ],
)
def test_subclass_missing_any_abstract_method_cannot_instantiate(cls: type[AccountsProvider]):
    with pytest.raises(TypeError):
        cls()  # pyright: ignore[reportAbstractUsage]


def test_full_subclass_instantiates_and_inherits_concrete_members():
    async def run() -> None:
        provider = _FakeAccounts()
        # The abstract members answer.
        methods = provider.login_methods()
        assert len(methods) == 1
        assert provider.display_name() == "Alpha"
        assert await provider.revoke_session("tai-sess-ok") == SessionRevocation()
        assert await provider.revoke_session("foreign") is None
        assert await provider.validate_token("tai-sess-ok") == AuthIdentity(user_id="u1", claims={})
        assert await provider.validate_token("nope") is None
        assert await provider.member_of("u1") is None
        # Inherited concrete members from IdentityProvider are locked in place.
        assert await provider.healthcheck() is None
        assert provider.readiness_targets() == ()

    asyncio.run(run())


# -- LoginOwningProvider ABC -------------------------------------------------


class _FakeLoginOwning(_FakeAccounts, LoginOwningProvider):
    """A provider that keeps login records but holds no credential it could attach."""

    def __init__(self, settings: object | None = None) -> None:
        super().__init__(settings)
        self.records: set[str] = {"rec-1"}

    async def has_login(self, user_id: str) -> bool:
        return user_id in self.records


def test_login_owning_provider_is_an_accounts_provider_but_not_an_attaching_one():
    provider = _FakeLoginOwning()
    assert isinstance(provider, AccountsProvider)
    assert isinstance(provider, LoginOwningProvider)
    assert not isinstance(provider, LoginAttachingProvider)
    assert not isinstance(_FakeAccounts(), LoginOwningProvider)


def test_login_owning_provider_requires_only_has_login():
    class _NoHasLogin(_FakeAccounts, LoginOwningProvider):
        pass

    assert LoginOwningProvider.__abstractmethods__ >= {"has_login"}
    assert "attach_login" not in LoginOwningProvider.__abstractmethods__
    with pytest.raises(TypeError):
        _NoHasLogin()  # pyright: ignore[reportAbstractUsage]


def test_login_owning_provider_answers_whether_it_keeps_a_record():
    async def run() -> None:
        provider = _FakeLoginOwning()
        assert await provider.has_login("rec-1") is True
        assert await provider.has_login("someone-else") is False

    asyncio.run(run())


def test_login_attaching_provider_owns_the_login_it_attaches():
    assert issubclass(LoginAttachingProvider, LoginOwningProvider)


# -- LoginAttachingProvider ABC ------------------------------------------------


class _FakeLoginAttaching(_FakeAccounts, LoginAttachingProvider):
    def __init__(self, settings: object | None = None) -> None:
        super().__init__(settings)
        self.logins: set[str] = set()

    async def has_login(self, user_id: str) -> bool:
        return user_id in self.logins

    async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
        self.logins.add(user_id)
        if credential.kind == "invite":
            return LoginAttachment(attached=True, invite_token="inv-1", login_path="/api/login/accept")
        return LoginAttachment(attached=True)


def test_login_attaching_provider_is_an_accounts_provider():
    # The mix-in is an AccountsProvider, so it flows through the same registry and
    # enforcement seam; a plain accounts provider is NOT a LoginAttachingProvider.
    provider = _FakeLoginAttaching()
    assert isinstance(provider, AccountsProvider)
    assert isinstance(provider, LoginAttachingProvider)
    assert not isinstance(_FakeAccounts(), LoginAttachingProvider)


def test_attach_login_is_abstract_until_implemented():
    class _NoAttach(_FakeAccounts, LoginAttachingProvider):
        async def has_login(self, user_id: str) -> bool:
            return False

    assert "attach_login" in LoginAttachingProvider.__abstractmethods__
    with pytest.raises(TypeError):
        _NoAttach()  # pyright: ignore[reportAbstractUsage]


def test_has_login_is_abstract_until_implemented():
    class _NoHasLogin(_FakeAccounts, LoginAttachingProvider):
        async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
            return LoginAttachment(attached=True)

    assert "has_login" in LoginAttachingProvider.__abstractmethods__
    with pytest.raises(TypeError):
        _NoHasLogin()  # pyright: ignore[reportAbstractUsage]


def test_has_login_answers_whether_the_provider_holds_a_login():
    async def run() -> None:
        provider = _FakeLoginAttaching()
        assert await provider.has_login("owner-1") is False
        await provider.attach_login("owner-1", credential=PasswordCredential(email="a@x.test", password="pw"))
        assert await provider.has_login("owner-1") is True
        assert await provider.has_login("someone-else") is False

    asyncio.run(run())


def test_attach_login_returns_the_attachment():
    async def run() -> None:
        provider = _FakeLoginAttaching()
        password = await provider.attach_login(
            "owner-1", credential=PasswordCredential(email="a@x.test", password="pw")
        )
        assert password == LoginAttachment(attached=True)
        invite = await provider.attach_login("owner-1", credential=InviteCredential(email="a@x.test"))
        assert invite.invite_token == "inv-1"
        assert invite.login_path == "/api/login/accept"

    asyncio.run(run())


# -- Protocols -----------------------------------------------------------------


class _StandInAdmin:
    async def create_principal(
        self,
        user_id: str,
        *,
        kind: str,
        display_name: str,
        created_by: str | None,
        role: str,
    ) -> None:
        return None

    async def apply_role(self, user_id: str, role: str) -> None:
        return None

    async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
        return None

    async def refuse_removals(self, user_ids: Collection[str], owned: OwnedChoice | None) -> None:
        return None

    async def set_user_disabled(
        self, user_id: str, disabled: bool, *, credential_write: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        return None

    async def principal_roles(self, user_ids: Sequence[str]) -> Mapping[str, str | None]:
        return dict.fromkeys(user_ids)

    async def role_exists(self, role: str) -> bool:
        return role == "editor"

    def acting_principal(self) -> str | None:
        return None

    async def remove_person_limits(self, person: str) -> None:
        return None


class _StandInSettings:
    def __init__(self) -> None:
        self.admin = _StandInAdmin()


def test_admin_services_protocol_is_runtime_checkable():
    assert isinstance(_StandInAdmin(), AccountsAdminServices)
    assert not isinstance(object(), AccountsAdminServices)


def test_admin_services_protocol_requires_principal_roles():
    class _NoRoles:
        async def create_principal(self, user_id: str, **_kwargs: object) -> None:
            return None

        async def apply_role(self, user_id: str, role: str) -> None:
            return None

        async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
            return None

        async def refuse_removals(self, user_ids: Collection[str], owned: OwnedChoice | None) -> None:
            return None

        async def set_user_disabled(self, user_id: str, disabled: bool) -> None:
            return None

        async def role_exists(self, role: str) -> bool:
            return True

        def acting_principal(self) -> str | None:
            return None

        async def remove_person_limits(self, person: str) -> None:
            return None

    assert not isinstance(_NoRoles(), AccountsAdminServices)


def test_admin_services_protocol_requires_remove_person_limits():
    class _NoPersonLimits:
        async def create_principal(self, user_id: str, **_kwargs: object) -> None:
            return None

        async def apply_role(self, user_id: str, role: str) -> None:
            return None

        async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
            return None

        async def refuse_removals(self, user_ids: Collection[str], owned: OwnedChoice | None) -> None:
            return None

        async def set_user_disabled(self, user_id: str, disabled: bool) -> None:
            return None

        async def principal_roles(self, user_ids: Sequence[str]) -> Mapping[str, str | None]:
            return dict.fromkeys(user_ids)

        async def role_exists(self, role: str) -> bool:
            return True

        def acting_principal(self) -> str | None:
            return None

    assert not isinstance(_NoPersonLimits(), AccountsAdminServices)


def test_admin_services_protocol_requires_role_exists():
    class _NoRoleRead:
        async def create_principal(self, user_id: str, **_kwargs: object) -> None:
            return None

        async def apply_role(self, user_id: str, role: str) -> None:
            return None

        async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
            return None

        async def refuse_removals(self, user_ids: Collection[str], owned: OwnedChoice | None) -> None:
            return None

        async def set_user_disabled(self, user_id: str, disabled: bool) -> None:
            return None

        async def principal_roles(self, user_ids: Sequence[str]) -> Mapping[str, str | None]:
            return dict.fromkeys(user_ids)

        def acting_principal(self) -> str | None:
            return None

        async def remove_person_limits(self, person: str) -> None:
            return None

    assert not isinstance(_NoRoleRead(), AccountsAdminServices)


def test_admin_services_protocol_requires_acting_principal():
    class _NoActingPrincipal:
        async def create_principal(self, user_id: str, **_kwargs: object) -> None:
            return None

        async def apply_role(self, user_id: str, role: str) -> None:
            return None

        async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
            return None

        async def refuse_removals(self, user_ids: Collection[str], owned: OwnedChoice | None) -> None:
            return None

        async def set_user_disabled(self, user_id: str, disabled: bool) -> None:
            return None

        async def principal_roles(self, user_ids: Sequence[str]) -> Mapping[str, str | None]:
            return dict.fromkeys(user_ids)

        async def role_exists(self, role: str) -> bool:
            return True

        async def remove_person_limits(self, person: str) -> None:
            return None

    assert not isinstance(_NoActingPrincipal(), AccountsAdminServices)


def test_admin_services_protocol_requires_refuse_removals():
    class _NoRemovalsJudged(_StandInAdmin):
        refuse_removals = None  # type: ignore[assignment]

    assert not isinstance(_NoRemovalsJudged(), AccountsAdminServices)


def test_remove_policy_takes_the_choice_over_what_the_principal_owns_with_no_default():
    owned = inspect.signature(AccountsAdminServices.remove_policy, eval_str=True).parameters["owned"]
    assert owned.default is inspect.Parameter.empty
    assert owned.annotation == Literal["keep", "delete"] | None


def test_last_admin_error_is_its_own_conflict_family():
    from tai42_contract.accounts import LastAdminError
    from tai42_contract.accounts.errors import MemberActionError
    from tai42_contract.errors import ErrorKind

    assert LastAdminError.__tai_error_kind__ is ErrorKind.CONFLICT
    assert not issubclass(LastAdminError, MemberActionError)


def test_settings_protocol_is_runtime_checkable():
    # ``admin`` (the injected policy-services implementation) is the only field the
    # contract names: a provider reads its own backing-store handles from its own
    # settings, so a stand-in carrying only ``admin`` satisfies the seam.
    assert isinstance(_StandInSettings(), AccountsProviderSettings)

    class _MissingAdmin:
        def __init__(self) -> None:
            self.something_else = object()

    assert not isinstance(_MissingAdmin(), AccountsProviderSettings)


# -- member-action error family ------------------------------------------------


def test_member_action_errors_are_one_family_classified_by_kind():
    # A contract-only provider raises these (it cannot import the application errors); each
    # resolves to the stable kind the invoke operation maps to a status, and all share one
    # base so a single catch reaches every correctable failure.
    assert issubclass(MemberActionNotFoundError, MemberActionError)
    assert issubclass(MemberActionConflictError, MemberActionError)
    assert issubclass(MemberActionBadRequestError, MemberActionError)
    assert error_kind(MemberActionError("rejected")) is ErrorKind.BAD_INPUT
    assert error_kind(MemberActionNotFoundError("missing")) is ErrorKind.NOT_FOUND
    assert error_kind(MemberActionConflictError("taken")) is ErrorKind.CONFLICT
    assert error_kind(MemberActionBadRequestError("malformed")) is ErrorKind.BAD_INPUT
