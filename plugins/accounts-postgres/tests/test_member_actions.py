"""The provider's member-admin actions: declaration, routing, guards, and compensation.

Drives :meth:`PostgresAccountsProvider.member_actions` and ``invoke_member_action`` against
the in-memory store + services fakes through the generic seam — including the mapping of
the platform's last-admin refusal and the create-invite compensation. A correctable failure
is raised as the matching contract member-action error, which the skeleton maps to a status.
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.accounts.errors import (
    MemberActionBadRequestError,
    MemberActionConflictError,
    MemberActionNotFoundError,
)
from tai42_contract.errors import CompletionOwedError
from tai42_kit.time_testing import poll_until, wait_reached

from tai42_accounts_postgres import service
from tai42_accounts_postgres.member_actions import (
    CANCEL_INVITE,
    INVITE_ROW_ACTIONS,
    INVITE_USER,
    MEMBER_ROW_ACTIONS,
    REMOVE_MEMBER,
    RESEND_INVITE,
    SEND_LOGIN_LINK,
    UPDATE_MEMBER,
    InviteLinkResult,
    InviteUserInput,
    NoInput,
    NoResult,
    RemoveMemberInput,
    UpdateMemberInput,
)
from tai42_accounts_postgres.provider import PostgresAccountsProvider

from .conftest import future


def _provider(wire) -> PostgresAccountsProvider:
    return PostgresAccountsProvider(wire.settings)


def _add_user(wire, user_id, *, email=None, role: str | None = "viewer", disabled=False, password_hash=None):
    """A login row plus its platform principal (role and disabled state) in the services fake."""
    wire.users.rows[user_id] = {
        "user_id": user_id,
        "email": email or f"{user_id}@x.y",
        "password_hash": password_hash,
        "disabled": disabled,
        "created_at": future(0),
    }
    wire.admin.roles[user_id] = role
    if disabled:
        wire.admin.disabled.add(user_id)


# -- declaration ----------------------------------------------------------------


def test_member_actions_declares_this_providers_actions(wire):
    actions = {a.id: a for a in _provider(wire).member_actions()}
    assert set(actions) == {
        INVITE_USER,
        RESEND_INVITE,
        CANCEL_INVITE,
        UPDATE_MEMBER,
        SEND_LOGIN_LINK,
        REMOVE_MEMBER,
    }

    assert actions[INVITE_USER].scope == "page"
    assert actions[INVITE_USER].input_model is InviteUserInput
    assert actions[INVITE_USER].result_model is InviteLinkResult
    assert actions[INVITE_USER].destructive is False
    assert actions[INVITE_USER].label.content == "Invite a user"

    assert actions[RESEND_INVITE].scope == "invite_row"
    assert actions[RESEND_INVITE].result_model is InviteLinkResult

    assert actions[CANCEL_INVITE].scope == "invite_row"
    assert actions[CANCEL_INVITE].destructive is True

    assert actions[UPDATE_MEMBER].scope == "member_row"
    assert actions[UPDATE_MEMBER].input_model is UpdateMemberInput

    assert actions[REMOVE_MEMBER].scope == "member_row"
    assert actions[REMOVE_MEMBER].destructive is True
    assert actions[REMOVE_MEMBER].input_model is RemoveMemberInput

    assert actions[SEND_LOGIN_LINK].scope == "member_row"
    assert actions[SEND_LOGIN_LINK].result_model is InviteLinkResult


def test_the_removal_of_a_member_is_the_action_that_ends_the_row_s_account(wire):
    ending = {action.id: action.ends_account for action in _provider(wire).member_actions() if action.ends_account}
    assert ending == {REMOVE_MEMBER: "member"}


def test_no_member_action_is_declared_without_the_accounts_database(wire, monkeypatch):
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD")
    assert _provider(wire).member_actions() == []


# -- invite_user ----------------------------------------------------------------


async def test_invite_link_follows_the_declared_hosted_ui(wire, hosted_ui):
    hosted_ui(login_path="/signin", invite_query_key="join")
    result = await _provider(wire).invoke_member_action(
        INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="viewer")
    )
    assert isinstance(result, InviteLinkResult)
    assert result.login_path == f"/signin?join={result.invite_token}"


async def test_invite_user_mints_link_and_creates_principal(wire):
    result = await _provider(wire).invoke_member_action(
        INVITE_USER, target=None, payload=InviteUserInput(email="New@X.Y", role="viewer")
    )
    assert isinstance(result, InviteLinkResult)
    assert result.invite_token.startswith("tai-inv-")
    assert result.login_path == f"/login?invite={result.invite_token}"
    # The human principal is created through the injected seam (row + role), keyed on the
    # normalized email as its display name; created_by is the principal acting, here none.
    (user_id,) = list(wire.users.rows)
    assert ("create_principal", user_id, "human", "new@x.y", None, "viewer") in wire.admin.calls
    # The login row is NULL-password (a pending invite); the role lives on the principal.
    assert wire.users.rows[user_id]["email"] == "new@x.y"
    assert wire.users.rows[user_id]["password_hash"] is None
    assert wire.admin.roles[user_id] == "viewer"
    assert service.invite_token_hash(result.invite_token) in wire.invites.rows


async def test_a_user_invited_by_an_administrator_s_key_names_the_administrator_as_its_creator(wire):
    wire.admin.acting = "usr-ada"
    token = set_request_user_id("ada-key")
    try:
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="viewer")
        )
    finally:
        reset_request_user_id(token)
    (created_by,) = [call[4] for call in wire.admin.calls if call[0] == "create_principal"]
    assert created_by == "usr-ada"


@pytest.mark.parametrize("email", [" ", "\t\n", "\x1f"])
def test_invite_user_input_refuses_a_blank_email(email):
    with pytest.raises(ValidationError, match="email is blank"):
        InviteUserInput(email=email, role="viewer")


async def test_invite_user_email_taken_conflict(wire):
    _add_user(wire, "usr-1", email="dup@x.y")
    with pytest.raises(MemberActionConflictError, match="email already registered"):
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="dup@x.y", role="viewer")
        )
    # The compensation removed the just-created principal; only the pre-seeded row remains.
    assert set(wire.users.rows) == {"usr-1"}


async def test_invite_user_unknown_role_bad_request_and_compensates(wire):
    wire.admin.known_roles = {"admin", "editor", "viewer"}
    with pytest.raises(MemberActionBadRequestError, match="unknown role"):
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="bogus")
        )
    assert wire.users.rows == {}
    assert wire.invites.rows == {}


async def test_invite_user_apply_role_failure_compensates(wire):
    wire.admin.fail_apply_role = True
    with pytest.raises(RuntimeError, match="apply_role boom"):
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="viewer")
        )
    assert wire.users.rows == {}
    assert wire.invites.rows == {}


async def test_invite_user_invite_mint_failure_compensates(wire, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("invite boom")

    monkeypatch.setattr(wire.invites, "create", boom)
    with pytest.raises(RuntimeError, match="invite boom"):
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="viewer")
        )
    # The half-created user and its login row were dropped — re-runnable.
    assert wire.users.rows == {}


async def test_invite_user_login_row_failure_compensates(wire, monkeypatch):
    async def down(*args, **kwargs):
        raise ConnectionError("pg down")

    monkeypatch.setattr(wire.users, "create_login", down)
    with pytest.raises(ConnectionError, match=r"^pg down$"):
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="viewer")
        )
    assert wire.admin.roles == {}
    assert wire.users.rows == {}
    assert wire.invites.rows == {}


async def test_invite_user_whose_create_owes_its_completion_is_undone_and_is_no_owed_answer(wire, monkeypatch, caplog):
    monkeypatch.setattr(service, "new_user_id", lambda: "usr-new")
    wire.admin.owing.add("usr-new")
    with pytest.raises(RuntimeError) as raised:
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="viewer")
        )
    assert not isinstance(raised.value, CompletionOwedError)
    assert str(raised.value) == (
        "the invite was undone: principal usr-new was created with the role viewer; "
        "its end is not yet complete: vendor down"
    )
    assert "usr-new" not in wire.admin.roles
    assert wire.users.rows == {}
    assert wire.invites.rows == {}
    (warned,) = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert "principal usr-new was removed; its end is not yet complete: vendor down" in warned


async def test_invite_user_email_taken_with_an_owed_undo_is_still_the_conflict(wire, monkeypatch):
    _add_user(wire, "usr-1", email="dup@x.y")
    create_login = wire.users.create_login

    async def taken_while_the_store_goes_down(user_id, *args, **kwargs):
        wire.admin.owing.add(user_id)
        return await create_login(user_id, *args, **kwargs)

    monkeypatch.setattr(wire.users, "create_login", taken_while_the_store_goes_down)
    with pytest.raises(MemberActionConflictError, match=r"^email already registered$"):
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="dup@x.y", role="viewer")
        )
    assert set(wire.users.rows) == {"usr-1"}
    assert set(wire.admin.roles) == {"usr-1"}


async def test_invite_user_mint_failure_with_an_owed_undo_is_still_the_mint_s_error(wire, monkeypatch):
    async def boom(*args, **kwargs):
        wire.admin.owing.update(wire.admin.roles)
        raise RuntimeError("invite boom")

    monkeypatch.setattr(wire.invites, "create", boom)
    with pytest.raises(RuntimeError, match=r"^invite boom$"):
        await _provider(wire).invoke_member_action(
            INVITE_USER, target=None, payload=InviteUserInput(email="new@x.y", role="viewer")
        )
    assert wire.users.rows == {}
    assert wire.admin.roles == {}


# -- update_member --------------------------------------------------------------


async def test_update_member_role_applies_template(wire):
    _add_user(wire, "usr-1", role="admin")  # another admin so the guard passes
    _add_user(wire, "usr-2", role="viewer")
    result = await _provider(wire).invoke_member_action(
        UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="admin")
    )
    assert isinstance(result, NoResult)
    assert ("apply_role", "usr-2", "admin") in wire.admin.calls
    assert ("principal_roles", ("usr-2",)) in wire.admin.calls
    assert wire.admin.roles["usr-2"] == "admin"


async def test_update_member_same_role_is_written_again(wire):
    _add_user(wire, "usr-2", role="viewer")
    await _provider(wire).invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="viewer"))
    assert [call for call in wire.admin.calls if call[0] == "apply_role"] == [("apply_role", "usr-2", "viewer")]


async def test_update_member_role_change_from_no_role(wire):
    _add_user(wire, "usr-2", role=None)
    await _provider(wire).invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="viewer"))
    assert ("apply_role", "usr-2", "viewer") in wire.admin.calls


@pytest.mark.parametrize("change", [{"role": "editor"}, {"disabled": True}, {"disabled": False}])
async def test_update_member_without_a_principal_is_a_conflict(wire, change):
    _add_user(wire, "usr-2", role="viewer")
    del wire.admin.roles["usr-2"]
    with pytest.raises(MemberActionConflictError, match=r"principal is gone.*remove the user"):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput.model_validate(change)
        )
    assert not [call for call in wire.admin.calls if call[0] in ("apply_role", "set_user_disabled")]


async def test_update_member_unknown_role_bad_request(wire):
    wire.admin.known_roles = {"admin", "editor", "viewer"}
    _add_user(wire, "usr-1", role="admin")
    _add_user(wire, "usr-2", role="viewer")
    with pytest.raises(MemberActionBadRequestError, match="unknown role"):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="bogus")
        )
    assert wire.admin.roles["usr-2"] == "viewer"


async def test_update_member_demote_allowed_when_another_admin_remains(wire):
    _add_user(wire, "usr-1", role="admin")
    _add_user(wire, "usr-2", role="admin")
    await _provider(wire).invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="viewer"))
    assert ("apply_role", "usr-2", "viewer") in wire.admin.calls
    assert wire.admin.roles["usr-2"] == "viewer"


async def test_update_member_disable_non_admin_needs_no_guard(wire):
    _add_user(wire, "usr-2", role="viewer")
    wire.sessions.rows["th"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    await _provider(wire).invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=True))
    assert ("set_user_disabled", "usr-2", "True") in wire.admin.calls
    assert "th" not in wire.sessions.rows
    assert wire.users.rows["usr-2"]["disabled"] is True


def _observe_credential_under_guard(wire, user_id: str, session: str | None = None) -> None:
    """Have the services fake record the member's row flag (and whether ``session`` lives) while its guard is held."""
    wire.admin.observe_under_guard = lambda: (
        wire.users.rows[user_id]["disabled"],
        None if session is None else session in wire.sessions.rows,
    )


async def test_update_member_disable_kills_credentials_under_the_platform_s_guard(wire):
    _add_user(wire, "usr-1", role="admin")
    _add_user(wire, "usr-2", role="admin")
    wire.sessions.rows["th-2"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    _observe_credential_under_guard(wire, "usr-2", "th-2")
    await _provider(wire).invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=True))
    assert ("set_user_disabled", "usr-2", "True") in wire.admin.calls
    assert wire.admin.observed_under_guard == [(True, False)]
    assert "th-2" not in wire.sessions.rows
    assert wire.users.rows["usr-2"]["disabled"] is True


async def test_update_member_reenable_clears_the_row_flag_under_the_platform_s_guard(wire):
    _add_user(wire, "usr-2", role="viewer", disabled=True)
    _observe_credential_under_guard(wire, "usr-2")
    await _provider(wire).invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=False))
    assert wire.admin.observed_under_guard == [(False, None)]
    assert wire.users.rows["usr-2"]["disabled"] is False
    assert ("set_user_disabled", "usr-2", "False") in wire.admin.calls


async def test_update_member_enable_sent_during_a_disable_s_end_step_waits_for_it_and_lands(wire):
    _add_user(wire, "usr-2", role="viewer")
    wire.admin.disable_step_release = asyncio.Event()
    provider = _provider(wire)
    disabling = asyncio.create_task(
        provider.invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=True))
    )
    await wait_reached(wire.admin.disable_step_reached, "the disable's end step")
    enabling = asyncio.create_task(
        provider.invoke_member_action(UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=False))
    )
    await poll_until(lambda: enabling.done() or wire.admin.guard_waiters > 0)
    assert not enabling.done()

    wire.admin.disable_step_release.set()
    await asyncio.gather(disabling, enabling)

    assert wire.admin.disabled == set()
    assert wire.users.rows["usr-2"]["disabled"] is False
    assert [call for call in wire.admin.calls if call[0] == "set_user_disabled"] == [
        ("set_user_disabled", "usr-2", "True"),
        ("set_user_disabled", "usr-2", "False"),
    ]


async def test_update_member_combined_demote_and_reenable_applies_both(wire):
    _add_user(wire, "usr-1", role="admin")  # the surviving admin
    _add_user(wire, "usr-2", role="admin", disabled=True)
    await _provider(wire).invoke_member_action(
        UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="user", disabled=False)
    )
    assert ("apply_role", "usr-2", "user") in wire.admin.calls
    assert wire.admin.roles["usr-2"] == "user"
    assert ("set_user_disabled", "usr-2", "False") in wire.admin.calls
    assert wire.users.rows["usr-2"]["disabled"] is False


async def test_update_member_combined_role_and_disable_applies_both(wire):
    _add_user(wire, "usr-1", role="admin")
    _add_user(wire, "usr-2", role="admin")
    await _provider(wire).invoke_member_action(
        UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="user", disabled=True)
    )
    assert ("apply_role", "usr-2", "user") in wire.admin.calls
    assert wire.admin.roles["usr-2"] == "user"
    assert ("set_user_disabled", "usr-2", "True") in wire.admin.calls
    assert wire.users.rows["usr-2"]["disabled"] is True


async def test_update_member_role_owing_its_completion_raises_the_platform_s_error(wire):
    _add_user(wire, "usr-2", role="viewer")
    wire.admin.owing.add("usr-2")
    with pytest.raises(CompletionOwedError) as raised:
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="editor")
        )
    assert str(raised.value) == ("principal usr-2 was given the role editor; its end is not yet complete: vendor down")
    assert wire.admin.roles["usr-2"] == "editor"


async def test_update_member_owed_role_change_sent_again_is_owed_until_the_platform_is_back(wire):
    _add_user(wire, "usr-2", role="viewer")
    wire.admin.owing.add("usr-2")

    async def change():
        return await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="editor")
        )

    for _ in range(2):
        with pytest.raises(CompletionOwedError, match=r"^principal usr-2 was given the role editor; "):
            await change()
    wire.admin.owing.clear()
    assert isinstance(await change(), NoResult)
    assert [call for call in wire.admin.calls if call[0] == "apply_role"] == [("apply_role", "usr-2", "editor")] * 3


async def test_update_member_role_owing_its_completion_leaves_the_disabled_state_and_says_so(wire):
    _add_user(wire, "usr-2", role="viewer")
    wire.admin.owing.add("usr-2")
    wire.sessions.rows["th"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    with pytest.raises(CompletionOwedError) as raised:
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(role="editor", disabled=True)
        )
    assert str(raised.value) == (
        "the member's role was changed; its disabled state is left as it was: "
        "principal usr-2 was given the role editor; its end is not yet complete: vendor down"
    )
    assert isinstance(raised.value.__cause__, CompletionOwedError)
    assert wire.admin.roles["usr-2"] == "editor"
    assert not any(call[0] == "set_user_disabled" for call in wire.admin.calls)
    assert "th" in wire.sessions.rows
    assert wire.users.rows["usr-2"]["disabled"] is False


async def test_update_member_disable_owing_its_completion_kills_credentials_then_raises_it(wire):
    _add_user(wire, "usr-2", role="viewer")
    wire.admin.owing.add("usr-2")
    wire.sessions.rows["th"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    with pytest.raises(CompletionOwedError, match=r"^principal usr-2 was disabled; its end is not yet complete"):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=True)
        )
    assert "th" not in wire.sessions.rows
    assert wire.users.rows["usr-2"]["disabled"] is True


async def test_update_member_enable_owing_its_completion_writes_both_homes_then_raises_it(wire):
    _add_user(wire, "usr-2", role="viewer", disabled=True)
    wire.admin.owing.add("usr-2")
    with pytest.raises(CompletionOwedError, match=r"^principal usr-2 was enabled; "):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=False)
        )
    assert wire.users.rows["usr-2"]["disabled"] is False
    assert "usr-2" not in wire.admin.disabled


async def test_update_member_cannot_disable_last_admin(wire):
    # The platform refuses; the plugin maps it to a conflict and kills no credential.
    _add_user(wire, "usr-1", role="admin")
    wire.sessions.rows["th"] = {"user_id": "usr-1", "last_seen_at": future(0), "absolute_expires_at": future()}
    with pytest.raises(MemberActionConflictError, match="last enabled admin"):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-1", payload=UpdateMemberInput(disabled=True)
        )
    assert "th" in wire.sessions.rows
    assert wire.users.rows["usr-1"]["disabled"] is False


async def test_update_member_disable_refused_for_an_end_nobody_receives_is_a_conflict(wire):
    # The platform refuses an end that holds things nobody can receive; no credential is killed.
    _add_user(wire, "usr-1", role="admin")
    _add_user(wire, "usr-2", role="user")
    wire.admin.holding.add("usr-2")
    wire.sessions.rows["th"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    with pytest.raises(MemberActionConflictError, match="no administrator is bound to perform it"):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-2", payload=UpdateMemberInput(disabled=True)
        )
    assert "th" in wire.sessions.rows
    assert wire.users.rows["usr-2"]["disabled"] is False


async def test_update_member_cannot_demote_last_admin(wire):
    _add_user(wire, "usr-1", role="admin")
    with pytest.raises(MemberActionConflictError, match="last enabled admin"):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="usr-1", payload=UpdateMemberInput(role="viewer")
        )
    assert wire.admin.roles["usr-1"] == "admin"


async def test_update_member_any_enabled_admin_principal_counts(wire):
    # An admin principal the platform holds outside this plugin (a keys-only owner) counts:
    # demoting the plugin's only admin user is allowed while it stays enabled.
    _add_user(wire, "usr-1", role="admin")
    wire.admin.roles["keys-only-owner"] = "admin"
    await _provider(wire).invoke_member_action(UPDATE_MEMBER, target="usr-1", payload=UpdateMemberInput(role="viewer"))
    assert wire.admin.roles["usr-1"] == "viewer"


async def test_update_member_unknown_user_not_found(wire):
    with pytest.raises(MemberActionNotFoundError, match="user not found"):
        await _provider(wire).invoke_member_action(
            UPDATE_MEMBER, target="ghost", payload=UpdateMemberInput(role="viewer")
        )


async def test_update_member_requires_target(wire):
    with pytest.raises(MemberActionBadRequestError, match="requires a target"):
        await _provider(wire).invoke_member_action(UPDATE_MEMBER, target=None, payload=UpdateMemberInput(role="viewer"))


# -- remove_member / cancel_invite ----------------------------------------------


async def test_remove_member_orders_policy_first(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    wire.sessions.rows["th"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    wire.invites.rows["ih"] = {"user_id": "usr-2", "expires_at": future(), "consumed_at": None}
    result = await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    assert isinstance(result, NoResult)
    assert ("remove_policy", "usr-2", None) in wire.admin.calls
    assert "usr-2" not in wire.users.rows
    assert wire.sessions.rows == {}
    assert wire.invites.rows == {}


@pytest.mark.parametrize("owned", ["keep", "delete"])
async def test_remove_member_carries_the_choice_over_what_the_member_owns(wire, owned):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    wire.admin.owning.add("usr-2")
    payload = RemoveMemberInput.model_validate({"owned": owned})
    await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=payload)
    assert ("remove_policy", "usr-2", owned) in wire.admin.calls
    assert "usr-2" not in wire.users.rows


async def test_remove_member_owning_things_with_no_choice_is_a_conflict_and_removes_nothing(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    wire.admin.owning.add("usr-2")
    with pytest.raises(MemberActionConflictError, match="owns things: choose to keep or delete them"):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    assert "usr-2" in wire.users.rows
    assert "usr-2" in wire.admin.roles


def test_remove_member_input_refuses_another_choice():
    with pytest.raises(ValidationError, match="owned"):
        RemoveMemberInput.model_validate({"owned": "archive"})


async def test_remove_member_removes_the_person_s_limits_after_the_principal(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    removals = [call for call in wire.admin.calls if call[0] in ("remove_policy", "remove_person_limits")]
    assert removals == [("remove_policy", "usr-2", None), ("remove_person_limits", "usr-2")]


async def test_cancel_invite_removes_the_person_s_limits(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash=None)
    wire.invites.rows["ih"] = {"user_id": "usr-2", "expires_at": future(), "consumed_at": None}
    await _provider(wire).invoke_member_action(CANCEL_INVITE, target="usr-2", payload=NoInput())
    assert ("remove_person_limits", "usr-2") in wire.admin.calls


async def test_a_refused_removal_keeps_the_person_s_limits(wire):
    _add_user(wire, "usr-1", role="admin", password_hash="h")
    with pytest.raises(MemberActionConflictError):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-1", payload=RemoveMemberInput())
    assert ("remove_person_limits", "usr-1") not in wire.admin.calls


async def test_member_of_answers_the_user_s_own_row(wire):
    _add_user(wire, "usr-active", email="a@x.test", password_hash="hash")
    _add_user(wire, "usr-pending", email="p@x.test")
    wire.invites.rows["th-1"] = {"user_id": "usr-pending", "expires_at": future(3600), "consumed_at": None}
    provider = _provider(wire)

    member = await provider.member_of("usr-active")
    assert member is not None
    assert (member.id, member.email, member.principal_ids) == ("usr-active", "a@x.test", ["usr-active"])
    assert member.actions == list(MEMBER_ROW_ACTIONS)

    pending = await provider.member_of("usr-pending")
    assert pending is not None
    assert (pending.id, pending.principal_ids) == ("usr-pending", ["usr-pending"])
    assert pending.actions == list(INVITE_ROW_ACTIONS)

    assert await provider.member_of("svc-not-ours") is None


async def test_member_of_and_the_listing_offer_a_login_link_to_a_person_with_no_password_and_no_invitation(wire):
    _add_user(wire, "usr-restored", email="r@x.test")
    provider = _provider(wire)

    (listed,) = (await provider.list_members()).members
    assert listed.actions == [UPDATE_MEMBER, SEND_LOGIN_LINK, REMOVE_MEMBER]
    assert await provider.member_of("usr-restored") == listed

    result = await provider.invoke_member_action(SEND_LOGIN_LINK, target="usr-restored", payload=NoInput())
    assert isinstance(result, InviteLinkResult)
    assert [invite.id for invite in (await provider.list_members()).invites] == ["usr-restored"]


async def test_member_of_a_person_with_no_principal_offers_no_login_link(wire):
    _add_user(wire, "usr-orphan")
    del wire.admin.roles["usr-orphan"]
    provider = _provider(wire)
    member = await provider.member_of("usr-orphan")
    assert member is not None
    assert member.actions == list(MEMBER_ROW_ACTIONS)
    assert (await provider.list_members()).members == [member]


async def test_remove_member_admin_allowed_when_another_admin_remains(wire):
    _add_user(wire, "usr-1", role="admin", password_hash="h")
    _add_user(wire, "usr-2", role="admin")  # the surviving admin
    await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-1", payload=RemoveMemberInput())
    assert ("remove_policy", "usr-1", None) in wire.admin.calls
    assert "usr-1" not in wire.users.rows


async def test_remove_member_cannot_delete_last_admin(wire):
    # The platform refuses before anything of the plugin's own is touched.
    _add_user(wire, "usr-1", role="admin", password_hash="h")
    wire.sessions.rows["th"] = {"user_id": "usr-1", "last_seen_at": future(0), "absolute_expires_at": future()}
    with pytest.raises(MemberActionConflictError, match="last enabled admin"):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-1", payload=RemoveMemberInput())
    assert "usr-1" in wire.users.rows
    assert "th" in wire.sessions.rows


async def test_remove_member_refused_for_an_end_nobody_receives_is_a_conflict(wire):
    # The platform refuses before anything of the plugin's own is touched.
    _add_user(wire, "usr-1", role="admin")
    _add_user(wire, "usr-2", role="user", password_hash="h")
    wire.admin.holding.add("usr-2")
    with pytest.raises(MemberActionConflictError, match="no administrator is bound to perform it"):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    assert "usr-2" in wire.users.rows
    assert ("remove_person_limits", "usr-2") not in wire.admin.calls


async def test_remove_member_retried_after_a_mid_way_failure_completes(wire, monkeypatch):
    # The principal goes first; when a later step fails, the user row is still there and the
    # removal is re-run: the retry finds the principal already gone and completes the rest.
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    wire.sessions.rows["th"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    real_delete = wire.sessions.delete_for_user

    async def failing_delete(user_id, keep_token_hash=None):
        raise RuntimeError("sessions store unavailable")

    monkeypatch.setattr(wire.sessions, "delete_for_user", failing_delete)
    with pytest.raises(RuntimeError, match="sessions store unavailable"):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    assert "usr-2" in wire.users.rows
    assert "usr-2" not in wire.admin.roles

    monkeypatch.setattr(wire.sessions, "delete_for_user", real_delete)
    result = await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    assert isinstance(result, NoResult)
    assert "usr-2" not in wire.users.rows
    assert wire.sessions.rows == {}


async def test_remove_member_owing_its_completion_removes_the_member_s_rows_then_raises_it(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    wire.admin.owing.add("usr-2")
    wire.sessions.rows["th"] = {"user_id": "usr-2", "last_seen_at": future(0), "absolute_expires_at": future()}
    wire.invites.rows["ih"] = {"user_id": "usr-2", "expires_at": future(), "consumed_at": None}
    with pytest.raises(CompletionOwedError, match=r"^principal usr-2 was removed; its end is not yet complete"):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    assert ("remove_person_limits", "usr-2") in wire.admin.calls
    assert wire.sessions.rows == {}
    assert wire.invites.rows == {}
    assert "usr-2" not in wire.users.rows


async def test_remove_member_whose_own_step_fails_after_an_owing_removal_raises_it_chained_from_the_owed_error(
    wire, monkeypatch
):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    wire.admin.owing.add("usr-2")

    async def failing_delete(user_id, keep_token_hash=None):
        raise RuntimeError("sessions store unavailable")

    monkeypatch.setattr(wire.sessions, "delete_for_user", failing_delete)
    with pytest.raises(RuntimeError, match="sessions store unavailable") as raised:
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="usr-2", payload=RemoveMemberInput())
    assert isinstance(raised.value.__context__, CompletionOwedError)
    assert "usr-2" in wire.users.rows


async def test_remove_member_unknown_not_found(wire):
    with pytest.raises(MemberActionNotFoundError, match="user not found"):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target="ghost", payload=RemoveMemberInput())


async def test_remove_member_requires_target(wire):
    with pytest.raises(MemberActionBadRequestError, match="requires a target"):
        await _provider(wire).invoke_member_action(REMOVE_MEMBER, target=None, payload=RemoveMemberInput())


async def test_cancel_invite_deletes_the_invited_user(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-pending", role="viewer", password_hash=None)
    wire.invites.rows["ih"] = {"user_id": "usr-pending", "expires_at": future(), "consumed_at": None}
    await _provider(wire).invoke_member_action(CANCEL_INVITE, target="usr-pending", payload=NoInput())
    assert "usr-pending" not in wire.users.rows
    assert wire.invites.rows == {}


async def test_cancel_invite_of_a_person_owning_things_is_a_conflict_and_removes_nothing(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-pending", role="viewer")
    wire.admin.owning.add("usr-pending")
    with pytest.raises(MemberActionConflictError, match="owns things"):
        await _provider(wire).invoke_member_action(CANCEL_INVITE, target="usr-pending", payload=NoInput())
    assert "usr-pending" in wire.users.rows


async def test_cancel_invite_refuses_a_person_who_has_joined(wire):
    _add_user(wire, "usr-1", role="admin")  # keeps an admin alive
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    with pytest.raises(MemberActionConflictError, match="already has a password"):
        await _provider(wire).invoke_member_action(CANCEL_INVITE, target="usr-2", payload=NoInput())
    assert "usr-2" in wire.users.rows
    assert "usr-2" in await wire.admin.principal_roles(["usr-2"])


# -- resend_invite --------------------------------------------------------------


async def test_resend_invite_for_pending_user(wire):
    _add_user(wire, "usr-2", role="viewer", password_hash=None)
    result = await _provider(wire).invoke_member_action(RESEND_INVITE, target="usr-2", payload=NoInput())
    assert isinstance(result, InviteLinkResult)
    assert result.invite_token.startswith("tai-inv-")
    assert service.invite_token_hash(result.invite_token) in wire.invites.rows


@pytest.mark.parametrize("action_id", [RESEND_INVITE, SEND_LOGIN_LINK])
async def test_a_login_link_is_a_conflict_when_password_set(wire, action_id):
    _add_user(wire, "usr-2", role="viewer", password_hash="h")
    with pytest.raises(MemberActionConflictError, match="already has a password"):
        await _provider(wire).invoke_member_action(action_id, target="usr-2", payload=NoInput())


async def test_resend_invite_unknown_not_found(wire):
    with pytest.raises(MemberActionNotFoundError, match="user not found"):
        await _provider(wire).invoke_member_action(RESEND_INVITE, target="ghost", payload=NoInput())


async def test_resend_invite_requires_target(wire):
    with pytest.raises(MemberActionBadRequestError, match="requires a target"):
        await _provider(wire).invoke_member_action(RESEND_INVITE, target=None, payload=NoInput())


# -- unknown action id ----------------------------------------------------------


async def test_invoke_unknown_action_not_found(wire):
    with pytest.raises(MemberActionNotFoundError, match="unknown member action"):
        await _provider(wire).invoke_member_action("nope", target=None, payload=NoInput())


# -- the per-row applicable action ids reported by list_members -----------------


async def test_list_members_rows_report_their_applicable_actions(wire):
    _add_user(wire, "usr-active", email="a@x.test", password_hash="hash", role="admin")
    _add_user(wire, "usr-pending", email="p@x.test", password_hash=None, role="viewer")
    wire.invites.rows["th-1"] = {"user_id": "usr-pending", "expires_at": future(3600), "consumed_at": None}

    listing = await _provider(wire).list_members()

    (member,) = listing.members
    assert member.principal_ids == ["usr-active"]
    assert member.actions == list(MEMBER_ROW_ACTIONS)

    (invite,) = listing.invites
    assert invite.role == "viewer"
    assert invite.actions == list(INVITE_ROW_ACTIONS)
