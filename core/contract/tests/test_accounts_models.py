"""Tests for the accounts login-method metadata models and the ``provision``
owner-parameter signature lock."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from tai42_contract.access_control.identity import ApiKeyIdentityProvider
from tai42_contract.accounts.models import (
    ButtonMethod,
    FormField,
    FormMethod,
    InviteCredential,
    InviteEntry,
    InviteRow,
    InvokeMemberActionRequest,
    InvokeMemberActionResult,
    LoginAttachment,
    LoginCredential,
    LoginMethod,
    LoginSession,
    MemberAction,
    MemberActionCatalog,
    MemberActionDescriptor,
    MemberDirectory,
    MemberEntry,
    MemberListing,
    MemberPrincipalState,
    MemberRow,
    PasswordCredential,
    SessionRevocation,
)
from tai42_contract.template import TemplatedText

from ._refusals import assert_frozen

_credential: TypeAdapter[PasswordCredential | InviteCredential] = TypeAdapter(LoginCredential)

_login_method: TypeAdapter[FormMethod | ButtonMethod] = TypeAdapter(LoginMethod)


# -- Discriminated union -------------------------------------------------------


def test_form_shape_yields_form_method():
    method = _login_method.validate_python(
        {
            "shape": "form",
            "id": "password",
            "title": "Sign in",
            "fields": [{"name": "email", "label": "Email"}],
            "submit_path": "/api/login/password",
        }
    )
    assert isinstance(method, FormMethod)


def test_button_shape_yields_button_method():
    method = _login_method.validate_python(
        {
            "shape": "button",
            "id": "oidc",
            "label": "Continue with SSO",
            "href": "/api/login/oidc/start",
        }
    )
    assert isinstance(method, ButtonMethod)


def test_unknown_shape_fails_validation():
    with pytest.raises(ValidationError):
        _login_method.validate_python({"shape": "magic", "id": "x"})


# -- extra="forbid" ------------------------------------------------------------


def test_form_field_forbids_unknown_keys():
    with pytest.raises(ValidationError):
        FormField.model_validate({"name": "email", "label": "Email", "nonsense": True})


def test_form_method_forbids_unknown_keys():
    with pytest.raises(ValidationError):
        FormMethod.model_validate(
            {
                "id": "password",
                "title": "Sign in",
                "fields": [FormField(name="email", label="Email")],
                "submit_path": "/api/login/password",
                "nonsense": True,
            }
        )


def test_button_method_forbids_unknown_keys():
    with pytest.raises(ValidationError):
        ButtonMethod.model_validate(
            {
                "id": "oidc",
                "label": "SSO",
                "href": "/api/login/oidc/start",
                "nonsense": True,
            }
        )


# -- FormMethod.purpose --------------------------------------------------------


def test_purpose_defaults_to_login():
    method = FormMethod(
        id="password",
        title="Sign in",
        fields=[FormField(name="email", label="Email")],
        submit_path="/api/login/password",
    )
    assert method.purpose == "login"


@pytest.mark.parametrize("purpose", ["login", "invite"])
def test_purpose_accepts_the_closed_enum(purpose: str):
    method = FormMethod.model_validate(
        {
            "id": "password",
            "title": "Sign in",
            "purpose": purpose,
            "fields": [FormField(name="email", label="Email")],
            "submit_path": "/api/login/password",
        }
    )
    assert method.purpose == purpose


def test_purpose_rejects_unknown_value():
    with pytest.raises(ValidationError):
        FormMethod.model_validate(
            {
                "id": "password",
                "title": "Sign in",
                "purpose": "signup",
                "fields": [FormField(name="email", label="Email")],
                "submit_path": "/api/login/password",
            }
        )


def test_fields_may_not_be_empty():
    with pytest.raises(ValidationError):
        FormMethod(id="password", title="Sign in", fields=[], submit_path="/api/login/password")


# -- Same-origin path guard ----------------------------------------------------


_NON_API_TARGETS = [
    "relative",
    "https://evil.example",
    "//evil.example",
    "/login/x",
    "/api",
    "/apix",
    "/api/../admin",
    "/api/../../logout",
    "/api/%2e%2e/admin",
    "/api/.%2e/admin",
    "/api/%2e./admin",
    "/api/%2E%2E/admin",
    "/api/.%2E/admin",
    "/api/%2E./admin",
    "/api\\..\\admin",
    "/api/..\t/evil",
    "/api/.\t./evil",
    "/api/..\n/evil",
    "/api/..\r/evil",
    "/api/.. ",
    "/api/..\x00",
    "/api/..\x1f",
]


@pytest.mark.parametrize("path", _NON_API_TARGETS)
def test_submit_path_rejects_non_api_targets(path: str):
    with pytest.raises(ValidationError):
        FormMethod(
            id="password",
            title="Sign in",
            fields=[FormField(name="email", label="Email")],
            submit_path=path,
        )


def test_submit_path_accepts_api_path():
    method = FormMethod(
        id="password",
        title="Sign in",
        fields=[FormField(name="email", label="Email")],
        submit_path="/api/login/password",
    )
    assert method.submit_path == "/api/login/password"


@pytest.mark.parametrize("href", _NON_API_TARGETS)
def test_href_rejects_non_api_targets(href: str):
    with pytest.raises(ValidationError):
        ButtonMethod(id="oidc", label="SSO", href=href)


def test_href_accepts_api_path():
    method = ButtonMethod(id="oidc", label="SSO", href="/api/login/oidc/start")
    assert method.href == "/api/login/oidc/start"


# -- FormField defaults --------------------------------------------------------


def test_form_field_defaults():
    field = FormField(name="email", label="Email")
    assert field.secret is False
    assert field.autocomplete is None


# -- Login credentials ---------------------------------------------------------


def test_password_credential_kind_and_yields_from_the_union():
    credential = _credential.validate_python({"kind": "password", "email": "a@x.test", "password": "pw"})
    assert isinstance(credential, PasswordCredential)
    assert credential.kind == "password"


def test_invite_credential_kind_and_yields_from_the_union():
    credential = _credential.validate_python({"kind": "invite", "email": "a@x.test"})
    assert isinstance(credential, InviteCredential)
    assert credential.kind == "invite"


def test_credential_unknown_kind_fails_validation():
    with pytest.raises(ValidationError):
        _credential.validate_python({"kind": "magic", "email": "a@x.test"})


def test_password_credential_requires_email_and_password():
    with pytest.raises(ValidationError):
        PasswordCredential(email="a@x.test", password="")  # empty password
    with pytest.raises(ValidationError):
        InviteCredential(email="")  # empty email


def test_login_attachment_defaults():
    attachment = LoginAttachment(attached=False)
    assert attachment.invite_token is None
    assert attachment.login_path is None


def test_login_session_carries_the_token_and_user_id():
    session = LoginSession(token="tai-sess-abc", user_id="u-1")
    assert session.model_dump() == {"token": "tai-sess-abc", "user_id": "u-1"}


def test_login_session_refuses_an_unknown_field():
    with pytest.raises(ValidationError):
        LoginSession.model_validate({"token": "tai-sess-abc", "user_id": "u-1", "extra": "x"})


def test_login_session_is_exported_from_the_accounts_package():
    from tai42_contract import accounts

    assert accounts.LoginSession is LoginSession


def test_session_revocation_defaults_to_no_end_session_url():
    assert SessionRevocation().end_session_url is None
    url = "https://issuer.example/logout?id_token_hint=abc"
    assert SessionRevocation(end_session_url=url).end_session_url == url


def test_session_revocation_refuses_an_unknown_field():
    with pytest.raises(ValidationError):
        SessionRevocation.model_validate({"end_session_url": None, "revoked": True})


# -- Membership listing shapes -------------------------------------------------


def test_member_entry_accepts_an_aware_created_at_and_normalizes_to_utc():
    created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2)))
    entry = MemberEntry(id="usr-1", email="a@x.test", created_at=created, principal_ids=["usr-1"])
    assert entry.created_at.tzinfo is UTC
    assert entry.created_at == created


def test_member_entry_rejects_a_naive_created_at():
    with pytest.raises(ValidationError):
        MemberEntry(
            id="usr-1",
            email="a@x.test",
            created_at=datetime(2026, 1, 2, 3, 4, 5),  # the naive timestamp under test
            principal_ids=["usr-1"],
        )


def test_member_entry_requires_non_empty_id_and_email():
    now = datetime.now(UTC)
    for field, value in (("id", ""), ("email", "")):
        kwargs = {"id": "usr-1", "email": "a@x.test", "created_at": now, "principal_ids": ["usr-1"]}
        kwargs[field] = value
        with pytest.raises(ValidationError):
            MemberEntry.model_validate(kwargs)


def test_roles_are_nullable_on_every_role_carrying_shape():
    # ``None`` on a principal or an invitation: the policy was not written from a role template.
    now = datetime.now(UTC)
    principal = MemberPrincipalState(user_id="usr-1", display_name="Name", disabled=False, role=None)
    invite = InviteEntry(id="usr-2", email="b@x.test", role=None, created_at=now, expires_at=now)
    row = MemberRow(
        id="usr-1",
        email="a@x.test",
        role=None,
        created_at=now,
        principals=[principal],
        disabled=False,
        handle="h",
        provider_name="Alpha",
    )
    invite_row = InviteRow(
        id="usr-2", email="b@x.test", role=None, created_at=now, expires_at=now, handle="h", provider_name="Alpha"
    )
    assert (principal.role, invite.role, row.role, invite_row.role) == (None, None, None, None)
    for model in (MemberPrincipalState, MemberRow, InviteRow, InviteEntry):
        assert model.model_json_schema()["properties"]["role"]["anyOf"][1] == {"type": "null"}


def test_member_entry_may_hold_no_principal_and_must_say_so():
    kwargs = {"id": "usr-1", "email": "a@x.test", "created_at": datetime.now(UTC)}
    assert MemberEntry.model_validate({**kwargs, "principal_ids": []}).principal_ids == []
    with pytest.raises(ValidationError):
        MemberEntry.model_validate(kwargs)


def test_member_entry_defaults_actions_to_empty_and_carries_declared_ids():
    entry = MemberEntry(id="usr-1", email="a@x.test", created_at=datetime.now(UTC), principal_ids=["usr-1"])
    assert entry.actions == []
    with_actions = MemberEntry(
        id="usr-1",
        email="a@x.test",
        created_at=datetime.now(UTC),
        principal_ids=["usr-1", "usr-1b"],
        actions=["disable", "remove"],
    )
    assert with_actions.actions == ["disable", "remove"]
    assert with_actions.principal_ids == ["usr-1", "usr-1b"]


def test_member_entry_forbids_extra_fields():
    with pytest.raises(ValidationError):
        MemberEntry.model_validate(
            {
                "id": "usr-1",
                "email": "a@x.test",
                "created_at": datetime.now(UTC),
                "principal_ids": ["usr-1"],
                "surprise": "x",
            }
        )


def test_invite_entry_requires_aware_timestamps():
    now = datetime.now(UTC)
    entry = InviteEntry(id="usr-2", email="b@x.test", role="viewer", created_at=now, expires_at=now)
    assert entry.created_at.tzinfo is UTC
    assert entry.expires_at.tzinfo is UTC
    with pytest.raises(ValidationError):
        InviteEntry(
            id="usr-2",
            email="b@x.test",
            role="viewer",
            created_at=now,
            expires_at=datetime(2026, 1, 2, 3, 4, 5),  # the naive timestamp under test
        )


def test_invite_entry_defaults_actions_to_empty_and_carries_declared_ids():
    now = datetime.now(UTC)
    entry = InviteEntry(id="usr-2", email="b@x.test", role="viewer", created_at=now, expires_at=now)
    assert entry.actions == []
    with_actions = InviteEntry(
        id="usr-2", email="b@x.test", role="viewer", created_at=now, expires_at=now, actions=["cancel", "resend"]
    )
    assert with_actions.actions == ["cancel", "resend"]


def test_member_listing_holds_members_and_invites():
    now = datetime.now(UTC)
    listing = MemberListing(
        members=[MemberEntry(id="usr-1", email="a@x.test", created_at=now, principal_ids=["usr-1"])],
        invites=[InviteEntry(id="usr-2", email="b@x.test", role="viewer", created_at=now, expires_at=now)],
    )
    assert [m.id for m in listing.members] == ["usr-1"]
    assert [i.id for i in listing.invites] == ["usr-2"]


def test_member_listing_requires_both_lists():
    with pytest.raises(ValidationError):
        MemberListing.model_validate({"members": []})


# -- Member-action declaration shapes ------------------------------------------


class _ActionInput(BaseModel):
    note: str


class _ActionResult(BaseModel):
    link: str


def test_member_action_carries_class_refs_and_is_frozen():
    action = MemberAction(
        id="resend",
        label=TemplatedText(id="resend.label"),
        scope="invite_row",
        input_model=_ActionInput,
        result_model=_ActionResult,
    )
    assert action.input_model is _ActionInput
    assert action.result_model is _ActionResult
    assert action.destructive is False
    assert action.ends_account is None
    assert_frozen(action)


def test_member_action_rejects_an_unknown_scope():
    with pytest.raises(ValidationError):
        MemberAction.model_validate(
            {
                "id": "x",
                "label": TemplatedText(content="x"),
                "scope": "footer",
                "input_model": _ActionInput,
                "result_model": _ActionResult,
            }
        )


def _ending_action(ends_account: str | None) -> MemberAction:
    return MemberAction(
        id="remove",
        label=TemplatedText(content="Remove"),
        scope="member_row",
        destructive=True,
        ends_account=ends_account,
        input_model=_ActionInput,
        result_model=_ActionResult,
    )


@pytest.mark.parametrize("ends_account", ["member", "login"])
def test_member_action_names_whose_account_it_ends(ends_account: str):
    assert _ending_action(ends_account).ends_account == ends_account


def test_member_action_refuses_an_empty_ends_account():
    with pytest.raises(ValidationError):
        _ending_action("")


@pytest.mark.parametrize("ends_account", ["member", "login", None])
def test_member_action_descriptor_says_whose_account_the_action_ends(ends_account: str | None):
    descriptor = MemberActionDescriptor(
        key="opaque-key",
        label="Remove",
        provider_name="Alpha",
        scope="member_row",
        destructive=True,
        ends_account=ends_account,
        input_schema={},
        result_schema={},
    )
    assert descriptor.model_dump(mode="json")["ends_account"] == ends_account


@pytest.mark.parametrize("missing_or_empty", [{}, {"ends_account": ""}])
def test_member_action_descriptor_requires_its_ends_account(missing_or_empty: dict[str, str]):
    with pytest.raises(ValidationError, match="ends_account"):
        MemberActionDescriptor.model_validate(
            {
                "key": "opaque-key",
                "label": "Remove",
                "provider_name": "Alpha",
                "scope": "member_row",
                "destructive": True,
                "input_schema": {},
                "result_schema": {},
                **missing_or_empty,
            }
        )


def test_member_action_descriptor_carries_opaque_key_and_rendered_schemas():
    descriptor = MemberActionDescriptor(
        key="opaque-key",
        label="Resend invite",
        provider_name="Alpha",
        scope="invite_row",
        destructive=False,
        ends_account=None,
        input_schema=_ActionInput.model_json_schema(),
        result_schema=_ActionResult.model_json_schema(),
    )
    catalog = MemberActionCatalog(actions=[descriptor])
    assert catalog.actions[0].key == "opaque-key"
    assert catalog.actions[0].provider_name == "Alpha"
    assert catalog.actions[0].input_schema["properties"]["note"]["type"] == "string"


@pytest.mark.parametrize("missing_or_empty", [{}, {"provider_name": ""}])
def test_member_action_descriptor_requires_a_provider_name(missing_or_empty: dict[str, str]):
    with pytest.raises(ValidationError, match="provider_name"):
        MemberActionDescriptor.model_validate(
            {
                "key": "opaque-key",
                "label": "Resend invite",
                "scope": "invite_row",
                "destructive": False,
                "ends_account": None,
                "input_schema": {},
                "result_schema": {},
                **missing_or_empty,
            }
        )


def test_member_row_carries_joined_principals_and_opaque_tokens():
    now = datetime.now(UTC)
    row = MemberRow(
        id="usr-1",
        email="a@x.test",
        role="editor",
        created_at=now,
        principals=[
            MemberPrincipalState(user_id="usr-1", display_name="Name", disabled=True, role="editor"),
            MemberPrincipalState(user_id="usr-1b", display_name="Name", disabled=False, role="editor"),
        ],
        disabled=False,
        handle="opaque-handle",
        provider_name="Alpha",
        action_keys=["k1", "k2"],
    )
    assert [(p.user_id, p.role) for p in row.principals] == [("usr-1", "editor"), ("usr-1b", "editor")]
    assert row.disabled is False
    assert row.handle == "opaque-handle"
    assert row.provider_name == "Alpha"


def test_member_row_of_a_person_the_platform_holds_names_no_provider():
    row = MemberRow(
        id="usr-1",
        email=None,
        role="editor",
        created_at=datetime.now(UTC),
        principals=[MemberPrincipalState(user_id="usr-1", display_name="Ada", disabled=False, role="editor")],
        disabled=False,
        handle=None,
        provider_name=None,
    )
    assert (row.email, row.handle, row.provider_name) == (None, None, None)


@pytest.mark.parametrize("field", ["email", "handle"])
def test_member_row_refuses_an_empty_provider_text(field: str):
    row: dict[str, Any] = {
        "id": "usr-1",
        "email": "a@x.test",
        "handle": "h",
        "role": None,
        "created_at": datetime.now(UTC),
        "principals": [],
        "disabled": False,
        "provider_name": "Alpha",
    }
    with pytest.raises(ValidationError):
        MemberRow.model_validate({**row, field: ""})


@pytest.mark.parametrize("missing_or_empty", [{}, {"provider_name": ""}])
def test_member_row_requires_a_provider_name(missing_or_empty: dict[str, str]):
    with pytest.raises(ValidationError):
        MemberRow.model_validate(
            {
                "id": "usr-1",
                "email": "a@x.test",
                "role": None,
                "created_at": datetime.now(UTC),
                "principals": [],
                "disabled": False,
                "handle": "h",
                **missing_or_empty,
            }
        )


def test_member_principal_state_carries_the_role_its_principal_holds():
    state = MemberPrincipalState(user_id="usr-1", display_name="Name", disabled=False, role="viewer")
    assert (state.user_id, state.disabled, state.role) == ("usr-1", False, "viewer")
    with pytest.raises(ValidationError):
        MemberPrincipalState(user_id="usr-1", display_name="Name", disabled=False, role="")


def test_member_principal_state_requires_its_role():
    with pytest.raises(ValidationError):
        MemberPrincipalState.model_validate({"user_id": "usr-1", "display_name": "Name", "disabled": False})


def test_invite_row_defaults_action_keys_and_directory_holds_rows():
    now = datetime.now(UTC)
    invite = InviteRow(
        id="usr-2", email="b@x.test", role="viewer", created_at=now, expires_at=now, handle="h", provider_name="Alpha"
    )
    assert invite.action_keys == []
    assert invite.provider_name == "Alpha"
    directory = MemberDirectory(members=[], invites=[invite])
    assert [i.id for i in directory.invites] == ["usr-2"]


@pytest.mark.parametrize("missing_or_empty", [{}, {"provider_name": ""}])
def test_invite_row_requires_a_provider_name(missing_or_empty: dict[str, str]):
    now = datetime.now(UTC)
    with pytest.raises(ValidationError):
        InviteRow.model_validate(
            {
                "id": "usr-2",
                "email": "b@x.test",
                "role": None,
                "created_at": now,
                "expires_at": now,
                "handle": "h",
                **missing_or_empty,
            }
        )


def test_invoke_request_ignores_unknown_top_level_keys_and_defaults_input():
    request = InvokeMemberActionRequest.model_validate({"action_key": "k", "surprise": "ignored"})
    assert request.action_key == "k"
    assert request.target_handle is None
    assert request.input == {}
    assert not hasattr(request, "surprise")


def test_invoke_result_forbids_extra_and_carries_opaque_result():
    result = InvokeMemberActionResult(result={"link": "https://x.test/one-time"})
    assert result.result == {"link": "https://x.test/one-time"}
    with pytest.raises(ValidationError):
        InvokeMemberActionResult.model_validate({"result": {}, "surprise": "x"})


# -- provision signature lock --------------------------------------------------


def test_provision_owner_user_id_is_keyword_only_and_required():
    param = inspect.signature(ApiKeyIdentityProvider.provision).parameters["owner_user_id"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty
    assert param.annotation == "str"


# -- OWNER_USER_ID_CLAIM contract lock -----------------------------------------


def test_owner_user_id_claim_value_and_reexport():
    from tai42_contract.access_control import OWNER_USER_ID_CLAIM

    assert OWNER_USER_ID_CLAIM == "owner_user_id"
