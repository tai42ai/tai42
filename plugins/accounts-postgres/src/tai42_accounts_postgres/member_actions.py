"""The provider's member-admin actions, declared and invoked through the generic seam.

An accounts provider declares its member-admin actions as data
(:meth:`~tai42_contract.accounts.provider.AccountsProvider.member_actions`) and performs
one on demand (``invoke_member_action``); the platform renders and routes them without
knowing what any of them mean. This module holds this provider's own declarations — invite
a user, send a new login link, cancel an invitation, change a member's role or access, and
remove a member — in its own vocabulary, with the Postgres bodies that back them.

Each action names its own input and result models. A correctable failure is raised as a
member-action error from :mod:`tai42_contract.accounts.errors`, so the generic invoke
operation maps it to the right status without this plugin importing the application:
a taken email or the platform's last-admin refusal is a conflict, an unknown target is
not-found, an unknown role is a bad request. The last-admin rule itself is the platform's:
every role change, disable and removal goes through the injected admin services, which
refuse a change that would leave no enabled admin principal. The one-time invite link a mint produces is
surfaced on the action's result model, the only place it is ever shown.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING, cast

from pydantic import BaseModel, Field, field_validator
from tai42_contract.accounts import MemberAction, OwnedChoice
from tai42_contract.accounts.errors import (
    LastAdminError,
    MemberActionBadRequestError,
    MemberActionConflictError,
    MemberActionNotFoundError,
    PrincipalEndRefusedError,
)
from tai42_contract.errors import CompletionOwedError
from tai42_contract.template import TemplatedText

from tai42_accounts_postgres import service
from tai42_accounts_postgres.stores import EmailTakenError

if TYPE_CHECKING:
    from tai42_contract.accounts import AccountsAdminServices, AccountsProviderSettings

logger = logging.getLogger(__name__)

# This provider's own member-action ids. The platform maps each to an opaque catalog key
# and never parses it; they are this plugin's private vocabulary.
INVITE_USER = "invite_user"
RESEND_INVITE = "resend_invite"
CANCEL_INVITE = "cancel_invite"
UPDATE_MEMBER = "update_member"
SEND_LOGIN_LINK = "send_login_link"
REMOVE_MEMBER = "remove_member"

# Which of this provider's actions apply to each kind of row, reported per row by
# ``list_members``. A member row offers a role/access change and removal, and a login link
# where the person has no password and no open invitation; an invitation offers a fresh
# login link and cancellation.
MEMBER_ROW_ACTIONS = (UPDATE_MEMBER, REMOVE_MEMBER)
NO_PASSWORD_ROW_ACTIONS = (UPDATE_MEMBER, SEND_LOGIN_LINK, REMOVE_MEMBER)
INVITE_ROW_ACTIONS = (RESEND_INVITE, CANCEL_INVITE)


class InviteUserInput(BaseModel):
    """The input for inviting a user: the new account's ``email`` and platform ``role``."""

    email: str = Field(min_length=1)
    role: str = Field(min_length=1)

    @field_validator("email")
    @classmethod
    def _stored_form(cls, value: str) -> str:
        return service.new_account_email(value)


class UpdateMemberInput(BaseModel):
    """The input for changing a member: an optional new ``role`` and/or ``disabled`` state."""

    role: str | None = None
    disabled: bool | None = None


class RemoveMemberInput(BaseModel):
    """The input for removing a member: ``owned``, whether what the member owns is kept or deleted.

    ``None`` says no choice was made, which the platform refuses for a member owning things.
    """

    owned: OwnedChoice | None = None


class InviteLinkResult(BaseModel):
    """A minted invite: the raw one-time token and its origin-relative login path, shown once."""

    invite_token: str
    login_path: str


class NoInput(BaseModel):
    """An action that takes no input beyond the row it targets."""


class NoResult(BaseModel):
    """An action that produces nothing to show."""


def declare_member_actions() -> list[MemberAction]:
    """This provider's member-admin actions, in its own vocabulary.

    Static, config-derived metadata. ``invite_user`` is a page-level action (it creates a
    new account); the others act on a row. A destructive action (cancel an invitation,
    remove a member) asks the caller to confirm. The labels ride as inline templated text,
    rendered by the platform's resource manager at the catalog door.
    """
    return [
        MemberAction(
            id=INVITE_USER,
            label=TemplatedText(content="Invite a user"),
            scope="page",
            destructive=False,
            input_model=InviteUserInput,
            result_model=InviteLinkResult,
        ),
        MemberAction(
            id=RESEND_INVITE,
            label=TemplatedText(content="Send a new login link"),
            scope="invite_row",
            destructive=False,
            input_model=NoInput,
            result_model=InviteLinkResult,
        ),
        MemberAction(
            id=CANCEL_INVITE,
            label=TemplatedText(content="Cancel invitation"),
            scope="invite_row",
            destructive=True,
            input_model=NoInput,
            result_model=NoResult,
        ),
        MemberAction(
            id=UPDATE_MEMBER,
            label=TemplatedText(content="Change role or access"),
            scope="member_row",
            destructive=False,
            input_model=UpdateMemberInput,
            result_model=NoResult,
        ),
        MemberAction(
            id=SEND_LOGIN_LINK,
            label=TemplatedText(content="Send a new login link"),
            scope="member_row",
            destructive=False,
            input_model=NoInput,
            result_model=InviteLinkResult,
        ),
        MemberAction(
            id=REMOVE_MEMBER,
            label=TemplatedText(content="Remove user"),
            scope="member_row",
            destructive=True,
            ends_account="member",
            input_model=RemoveMemberInput,
            result_model=NoResult,
        ),
    ]


async def invoke(
    settings: AccountsProviderSettings, action_id: str, *, target: str | None, payload: BaseModel
) -> BaseModel:
    """Perform this provider's action named ``action_id`` against ``target``.

    ``payload`` is the already-validated instance of the action's declared input model. A
    correctable failure raises a member-action error the invoke operation maps to a status.
    """
    if action_id == INVITE_USER:
        return await _invite_user(settings, cast("InviteUserInput", payload))
    if action_id in (RESEND_INVITE, SEND_LOGIN_LINK):
        return await _send_login_link(target)
    if action_id == CANCEL_INVITE:
        return await _cancel_invite(settings, target)
    if action_id == UPDATE_MEMBER:
        return await _update_member(settings, target, cast("UpdateMemberInput", payload))
    if action_id == REMOVE_MEMBER:
        return await _remove_user(settings, target, cast("RemoveMemberInput", payload).owned)
    raise MemberActionNotFoundError(f"unknown member action {action_id!r}")


async def _invite_user(settings: AccountsProviderSettings, payload: InviteUserInput) -> InviteLinkResult:
    """Create a human principal with a NULL-password login and a one-time invite.

    Create the principal (its row and role) through the injected admin services, create its
    password-less login row, then mint the invite. A create that owes its completion, and any failure
    of the login row or the mint, compensates — any invite and the login row are dropped and the
    principal removed — so an invite stays re-runnable and leaves no login-less account. An undo that
    fails raises, what it did not reach standing.
    """
    email = payload.email
    admin = settings.admin
    user_id = service.new_user_id()

    async def _cleanup() -> None:
        await service.invites_store().delete_for_user(user_id)
        await service.users_store().delete(user_id)
        # remove_policy deletes the principal row and its policy (and revokes owned keys).
        try:
            await admin.remove_policy(user_id, None)
        except CompletionOwedError as exc:
            # The principal is gone, so the undo holds without what the platform still owes of it.
            logger.warning("accounts-postgres: the invite of %s was undone; %s", user_id, exc)

    try:
        await admin.create_principal(
            user_id,
            kind="human",
            display_name=email,
            created_by=admin.acting_principal(),
            role=payload.role,
        )
    except KeyError as exc:
        # Unknown role name; create_principal wrote nothing.
        raise MemberActionBadRequestError(f"unknown role: {payload.role!r}") from exc
    except CompletionOwedError as exc:
        await _cleanup()
        raise RuntimeError(f"the invite was undone: {exc}") from exc

    try:
        await service.users_store().create_login(user_id, email, password_hash=None)
        raw_invite = await service.mint_invite(user_id)
    except EmailTakenError as exc:
        await _cleanup()
        raise MemberActionConflictError("email already registered") from exc
    except Exception:
        await _cleanup()
        raise

    return InviteLinkResult(invite_token=raw_invite, login_path=service.invite_login_path(raw_invite))


async def _send_login_link(target: str | None) -> InviteLinkResult:
    """Mint the invite of a person who has not set a password yet, replacing any live one.

    A conflict once a password is set — a set password rotates through the self-service
    password route, not an admin invite.
    """
    if target is None:
        raise MemberActionBadRequestError("sending a login link requires a target person")
    await _require_no_password(target)
    raw_invite = await service.mint_invite(target)
    return InviteLinkResult(invite_token=raw_invite, login_path=service.invite_login_path(raw_invite))


async def _cancel_invite(settings: AccountsProviderSettings, target: str | None) -> NoResult:
    """Remove the invited person; a conflict once a password is set, for they are a member then."""
    if target is None:
        raise MemberActionBadRequestError("cancelling an invitation requires a target invitation")
    await _require_no_password(target)
    return await _remove_user(settings, target, None)


async def _require_no_password(user_id: str) -> None:
    """Refuse an invitation's action on a person who is gone or has set a password."""
    existing = await service.users_store().get_by_user_id(user_id)
    if existing is None:
        raise MemberActionNotFoundError("user not found")
    if existing["password_hash"] is not None:
        raise MemberActionConflictError("user already has a password")


async def _update_member(
    settings: AccountsProviderSettings, target: str | None, payload: UpdateMemberInput
) -> NoResult:
    """Change a member's role and/or disabled state.

    A role change goes through the admin services, which refuse the last enabled admin (a conflict).
    A role named is written every time, the one the principal holds too, so the same change sent again
    finishes what an earlier one still owed. A request naming
    ``disabled`` disables or enables through the platform's seam every time, with this plugin's
    credential steps as the seam's credential write, run under the platform's guard with the
    principal's change: a disable deletes the member's sessions and marks its row, an enable
    clears the row's mark. A disable's refusal by the guard (the last enabled admin, an end that
    holds things nobody can receive) is a conflict with the guard's text, nothing written; a
    change that landed owing its completion raises it after the credential steps ran. A role change
    that landed owing its completion ends the request there, the disabled state not written, and the
    error says so.
    """
    if target is None:
        raise MemberActionBadRequestError("changing a member requires a target member")
    store = service.users_store()
    existing = await store.get_by_user_id(target)
    if existing is None:
        raise MemberActionNotFoundError("user not found")
    admin = settings.admin

    await _require_principal(admin, target)
    if payload.role is not None:
        await _change_role(admin, target, payload.role, disabled_too=payload.disabled is not None)

    if payload.disabled is not None:
        if payload.disabled:
            try:
                await admin.set_user_disabled(target, True, credential_write=partial(_credential_disabled, target))
            except (LastAdminError, PrincipalEndRefusedError) as exc:
                raise MemberActionConflictError(str(exc)) from exc
        else:
            await admin.set_user_disabled(target, False, credential_write=partial(store.set_disabled, target, False))

    return NoResult()


async def _change_role(admin: AccountsAdminServices, user_id: str, role: str, *, disabled_too: bool) -> None:
    """Give ``user_id`` role ``role``, the platform's refusals raised as member-action errors.

    A change that landed owing its completion raises it; where the request names ``disabled`` too,
    raised from it is one that says the disabled state was left as it was.
    """
    try:
        await admin.apply_role(user_id, role)
    except LastAdminError as exc:
        raise MemberActionConflictError(str(exc)) from exc
    except KeyError as exc:
        # Unknown role name; ``apply_role`` wrote nothing.
        raise MemberActionBadRequestError(f"unknown role: {role!r}") from exc
    except CompletionOwedError as exc:
        if not disabled_too:
            raise
        raise CompletionOwedError("the member's role was changed", "its disabled state is left as it was", exc) from exc


async def _credential_disabled(user_id: str) -> None:
    """Delete ``user_id``'s sessions, then mark its row disabled."""
    await service.sessions_store().delete_for_user(user_id)
    await service.users_store().set_disabled(user_id, True)


async def _require_principal(admin: AccountsAdminServices, user_id: str) -> None:
    """Refuse, as a conflict, to change a user with no principal: only its removal is left."""
    if user_id not in await admin.principal_roles([user_id]):
        raise MemberActionConflictError("this user's principal is gone, so there is nothing to change; remove the user")


async def _remove_user(settings: AccountsProviderSettings, target: str | None, owned: OwnedChoice | None) -> NoResult:
    """Delete a person, member or invited, ``owned`` the choice over what they own.

    The principal's policy goes first through the admin services (revoking owned keys),
    which refuse the last enabled admin, an end that holds things nobody can receive and one of an
    owner of things with no choice made (each a conflict, nothing removed); then the person's
    per-person settings override, the sessions, the invites and the row. These steps run whether
    the platform's removal completed or still owes its completion, which is raised again after
    them. A mid-way failure leaves a re-deletable user, never an orphaned live credential: a re-run
    finds the principal already removed and completes the remaining steps.
    """
    if target is None:
        raise MemberActionBadRequestError("removing a member requires a target member")
    store = service.users_store()
    existing = await store.get_by_user_id(target)
    if existing is None:
        raise MemberActionNotFoundError("user not found")
    admin = settings.admin
    # The principal is absent only when an earlier run of this removal took it and then
    # failed on a later step; the re-run goes on with the steps that did not complete.
    if target in await admin.principal_roles([target]):
        try:
            await admin.remove_policy(target, owned)
        except (LastAdminError, PrincipalEndRefusedError) as exc:
            raise MemberActionConflictError(str(exc)) from exc
        except CompletionOwedError:
            await _member_rows_removed(admin, target)
            raise
    await _member_rows_removed(admin, target)
    return NoResult()


async def _member_rows_removed(admin: AccountsAdminServices, user_id: str) -> None:
    """Remove ``user_id``'s per-person settings override, sessions, invites and row, in that order."""
    await admin.remove_person_limits(user_id)
    await service.sessions_store().delete_for_user(user_id)
    await service.invites_store().delete_for_user(user_id)
    await service.users_store().delete(user_id)
