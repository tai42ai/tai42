"""The two provider abilities the principal and setup doors read, proven with neutral providers.

A provider that only keeps login records (``LoginOwningProvider``) is asked before a principal
DELETE but never before a disable, never handed a setup credential, and never advertised as a
setup login. A provider that holds a credential (``LoginAttachingProvider``) is asked before
both and is the one the setup door hands the owner's credential to.
"""

from __future__ import annotations

from pydantic import BaseModel
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider
from tai42_contract.accounts import LoginAttachingProvider, LoginOwningProvider
from tai42_contract.accounts.models import (
    FormField,
    FormMethod,
    LoginAttachment,
    LoginCredential,
    LoginMethod,
    MemberAction,
    MemberEntry,
    MemberListing,
    SessionRevocation,
)

from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.operations import setup as setup_ops


class _RecordsOnly(LoginOwningProvider):
    """Keeps login records for principals; holds no credential it could attach."""

    def login_methods(self) -> list:  # pragma: no cover - unused
        return []

    async def validate_token(self, token: str) -> AuthIdentity | None:  # pragma: no cover - unused
        return None

    async def revoke_session(self, token: str) -> SessionRevocation | None:  # pragma: no cover - unused
        return None

    async def list_members(self) -> MemberListing:  # pragma: no cover - unused
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:  # pragma: no cover - unused
        return None

    def display_name(self) -> str:
        return "Alpha"

    def member_actions(self) -> list[MemberAction]:  # pragma: no cover - unused
        return []

    async def invoke_member_action(  # pragma: no cover - unused
        self, action_id: str, *, target: str | None, payload: BaseModel
    ) -> BaseModel:
        raise ValueError(action_id)

    async def has_login(self, user_id: str) -> bool:  # pragma: no cover - unused
        return False


class _WithCredential(_RecordsOnly, LoginAttachingProvider):
    """Holds a credential it can attach, and offers the login method that takes it."""

    def login_methods(self) -> list[LoginMethod]:
        return [
            FormMethod(
                id="password",
                title="Sign in",
                purpose="login",
                fields=[FormField(name="password", label="Password", secret=True)],
                submit_path="/api/login/alpha",
            )
        ]

    async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:  # pragma: no cover
        return LoginAttachment(attached=True)


class _SwitchedOff(_WithCredential):
    """Could hold a credential, and offers no login method while it is off."""

    def login_methods(self) -> list[LoginMethod]:
        return []


def test_a_records_only_provider_fences_delete_but_not_disable(
    active_auth_providers: dict[str, IdentityProvider],
) -> None:
    records = _RecordsOnly()
    active_auth_providers["records"] = records
    assert principals_ops._login_owning_providers() == [("records", records)]
    assert principals_ops._login_attaching_providers() == []


def test_a_credential_provider_fences_both(active_auth_providers: dict[str, IdentityProvider]) -> None:
    records, credential = _RecordsOnly(), _WithCredential()
    active_auth_providers["b-records"] = records
    active_auth_providers["a-credential"] = credential
    assert principals_ops._login_owning_providers() == [("a-credential", credential), ("b-records", records)]
    assert principals_ops._login_attaching_providers() == [("a-credential", credential)]


def test_the_setup_door_hands_no_credential_to_a_records_only_provider(
    active_auth_providers: dict[str, IdentityProvider],
) -> None:
    # A records-only provider sorting first is not the setup door's attach target.
    active_auth_providers["a-records"] = _RecordsOnly()
    assert setup_ops.active_login_attaching_provider() is None
    credential = _WithCredential()
    active_auth_providers["b-credential"] = credential
    assert setup_ops.active_login_attaching_provider() is credential


def test_the_setup_door_passes_over_a_credential_provider_that_offers_no_login_method(
    active_auth_providers: dict[str, IdentityProvider],
) -> None:
    active_auth_providers["a-off"] = _SwitchedOff()
    assert setup_ops.active_login_attaching_provider() is None
    credential = _WithCredential()
    active_auth_providers["b-credential"] = credential
    assert setup_ops.active_login_attaching_provider() is credential
