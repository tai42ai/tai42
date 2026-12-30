"""``PostgresAccountsProvider`` — session-token validation, login methods, login attachment.

Storage is the plugin's own Postgres schema; login throttling lives in the injected
Redis. Registered at import. As a :class:`LoginAttachingProvider` it can attach the
owner's login for the platform setup door.

The provider is off while the accounts database has no password: it offers no login method
and no member action, holds nobody and no session, and has no store to probe.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from tai42_contract.access_control.identity import AuthIdentity, ReadinessTarget
from tai42_contract.accounts import (
    FormField,
    FormMethod,
    InviteEntry,
    LoginAttachError,
    LoginAttachingProvider,
    LoginAttachment,
    LoginCredential,
    LoginMethod,
    MemberAction,
    MemberEntry,
    MemberListing,
    SessionRevocation,
)
from tai42_kit.accounts.registry import register_accounts_provider
from tai42_kit.accounts.sessions import is_session_token, session_token_hash
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import component_store_settings

from tai42_accounts_postgres import member_actions, service
from tai42_accounts_postgres.db import COMPONENT, accounts_store_configured
from tai42_accounts_postgres.hashing import hash_password_async
from tai42_accounts_postgres.settings import accounts_settings

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from tai42_contract.accounts import AccountsProviderSettings

logger = logging.getLogger(__name__)

# ``last_seen_at`` is written only when more than this stale, sparing a PG UPDATE
# per request on a busy session.
_TOUCH_THROTTLE_SECONDS = 60


class PostgresAccountsProvider(LoginAttachingProvider):
    """Validate sessions, declare login methods, and attach the owner's login at setup."""

    def __init__(self, settings: AccountsProviderSettings) -> None:
        """Bind the injected ``settings`` (the application's ``admin`` services) to this instance."""
        # The injected settings carry the application's policy ``admin`` services; the
        # plugin's own backing-store configuration lives in ``accounts_settings()``. The
        # settings live on the INSTANCE; the epoch records this provider so the routes
        # resolve it through the accounts facet — no module holder to leak on a failed build.
        self.settings = settings

    async def validate_token(self, token: str) -> AuthIdentity | None:
        """The :class:`AuthIdentity` for a live session ``token``, or ``None`` when it is not ours or invalid.

        Fails CLOSED: a store error raises rather than reading as an invalid credential. An
        expired or idle-timed-out session is deleted and reads as ``None``.
        """
        # Fast-reject non-session tokens without a DB hit so resolution moves on.
        if not is_session_token(token) or not accounts_store_configured():
            return None

        token_hash = session_token_hash(token)
        store = service.sessions_store()
        try:
            row = await store.resolve(token_hash)
        except Exception:
            # Fail closed: RAISE, never return None (which reads as invalid-credential).
            logger.exception("accounts: session resolve failed")
            raise

        if row is None:
            return None

        now = datetime.now(UTC)
        user_id = row["user_id"]

        if row["disabled"]:
            # Leave the row so an admin can re-enable; the disabled join kills the
            # live session on its next request regardless.
            logger.info("accounts: refused session for disabled user %s", user_id)
            return None
        if now >= row["absolute_expires_at"]:
            logger.info("accounts: session for %s past absolute expiry; deleting", user_id)
            await store.delete(token_hash)
            return None
        idle = (now - row["last_seen_at"]).total_seconds()
        if idle >= accounts_settings().session_idle_seconds:
            logger.info("accounts: session for %s idle-expired; deleting", user_id)
            await store.delete(token_hash)
            return None

        if idle > _TOUCH_THROTTLE_SECONDS:
            await store.touch(token_hash, now)

        return AuthIdentity(
            user_id=user_id,
            claims={"email": row["email"], "kind": "session"},
        )

    def display_name(self) -> str:
        """The name the platform shows beside this provider's accounts and actions."""
        return "Postgres"

    def login_methods(self) -> list[LoginMethod]:
        """The login methods the sign-in UI renders: password sign-in and invite acceptance; none while off."""
        if not accounts_store_configured():
            return []
        # Static config-derived metadata. Submit paths resolve through the login
        # router's mount base (captured at its import) so an operator remap of the
        # route base moves them too.
        from tai42_accounts_postgres.routes_login import submit_path

        return [
            FormMethod(
                id="password",
                title="Sign in",
                purpose="login",
                fields=[
                    FormField(name="email", label="Email", autocomplete="email"),
                    FormField(name="password", label="Password", secret=True, autocomplete="current-password"),
                ],
                submit_path=submit_path("/password"),
            ),
            FormMethod(
                id="invite",
                title="Set your password",
                purpose="invite",
                fields=[
                    FormField(name="password", label="Password", secret=True, autocomplete="new-password"),
                    FormField(
                        name="password_confirm",
                        label="Confirm password",
                        secret=True,
                        autocomplete="new-password",
                    ),
                ],
                submit_path=submit_path("/invite/accept"),
            ),
        ]

    async def list_members(self) -> MemberListing:
        """The deployment's people and its open invitations.

        A user awaiting an open invitation is an INVITE, carrying that
        invitation's expiry, while its principal stands; every other user is a MEMBER. The two lists are disjoint and
        total — each user appears exactly once, so a user in any anomalous in-between state
        is shown as a member rather than dropped. Store errors propagate (fail loud).

        A user with no password and no open invitation is a member offered a login link, while
        its principal stands.

        Each member carries the platform principal id it holds (this provider provisions one
        principal per user, keyed by ``user_id``) so the Members aggregator joins the
        access-control ``disabled`` state and the role from the platform's own records; the
        provider reports neither (``users.disabled`` stays this plugin's private
        bookkeeping). Each invite's role is the one its principal holds, read for every
        user with no password in one ``principal_roles`` call; an invited user with no principal is a
        member, since its invitation can sign nobody in. Each row names the provider's own action ids that apply to it.
        """
        if not accounts_store_configured():
            return MemberListing(members=[], invites=[])
        rows = await service.users_store().list()
        open_invites = await service.invites_store().list_open()
        # The two reads are not one snapshot: a person invited between them is in the second alone.
        no_password = [row["user_id"] for row in rows if not row["has_password"]]
        roles = await self.settings.admin.principal_roles(
            list(dict.fromkeys([*no_password, *(row["user_id"] for row in open_invites)]))
        )
        invited = [row for row in open_invites if row["user_id"] in roles]
        invited_ids = {row["user_id"] for row in invited}
        members = [
            _member_entry(row, _member_row_actions(row, roles)) for row in rows if row["user_id"] not in invited_ids
        ]
        invites = [
            InviteEntry(
                id=row["user_id"],
                email=row["email"],
                role=roles[row["user_id"]],
                created_at=row["created_at"],
                expires_at=row["expires_at"],
                actions=list(member_actions.INVITE_ROW_ACTIONS),
            )
            for row in invited
        ]
        return MemberListing(members=members, invites=invites)

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        """The user holding ``principal_id`` (this provider's one principal per user, its ``user_id``), or ``None``.

        The user's own row, read once, as a :class:`MemberEntry`: a member exactly as
        :meth:`list_members` lists it; a user awaiting an open invitation as a member row carrying
        that invitation's actions, whatever row :meth:`list_members` gives them. A store error
        propagates (fail loud).
        """
        if not accounts_store_configured():
            return None
        row = await service.users_store().get_member(principal_id)
        if row is None:
            return None
        if row["invited"]:
            return _member_entry(row, member_actions.INVITE_ROW_ACTIONS)
        roles = {} if row["has_password"] else await self.settings.admin.principal_roles([principal_id])
        return _member_entry(row, _member_row_actions(row, roles))

    def member_actions(self) -> list[MemberAction]:
        """Declare this provider's member-admin actions (static metadata); none while off."""
        return member_actions.declare_member_actions() if accounts_store_configured() else []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        """Perform this provider's action ``action_id`` against ``target`` with ``payload``.

        ``payload`` is the already-validated instance of the action's declared input model.
        A correctable failure raises a member-action error from
        :mod:`tai42_contract.accounts.errors`, which the invoke operation maps to a status.
        """
        return await member_actions.invoke(self.settings, action_id, target=target, payload=payload)

    async def has_login(self, user_id: str) -> bool:
        """Whether an ``accounts_users`` login row exists for principal ``user_id``.

        The principals door reads this to route a disable/delete: a human whose
        password login lives here is disabled and removed through this provider's member
        actions on the Members page, not the principals door. A store error propagates
        (fail closed).
        """
        return accounts_store_configured() and await service.users_store().get_by_user_id(user_id) is not None

    async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
        """Attach the owner's interactive login to the EXISTING principal ``user_id``.

        Called by the platform setup door once the owner principal is created. A
        :class:`PasswordCredential` sets the password now and returns ``attached=True``;
        an :class:`InviteCredential` leaves the password unset and returns the one-time
        invite link on the attachment. Either way the ``accounts_users`` login row is
        created for the owner. A blank email, a too-short
        password and a provider that is off raise :class:`~tai42_contract.accounts.errors.LoginAttachError`; a login
        already existing for the principal or a taken email raises
        :class:`~tai42_contract.accounts.errors.LoginConflictError` (through the store's
        :class:`LoginExistsError`/:class:`EmailTakenError`) — the setup door surfaces the
        failure and stays retriable.
        """
        if not accounts_store_configured():
            raise LoginAttachError("the accounts database is not configured")
        try:
            email = service.new_account_email(credential.email)
        except ValueError as exc:
            raise LoginAttachError(str(exc)) from exc
        store = service.users_store()
        if credential.kind == "password":
            too_short = service.password_too_short(credential.password)
            if too_short is not None:
                raise LoginAttachError(too_short)
            password_hash = await hash_password_async(credential.password)
            await store.create_login(user_id, email, password_hash)
            return LoginAttachment(attached=True)

        # An invite credential: create the password-less login row, then mint the
        # one-time invite. If the invite mint fails, drop the just-created row so the
        # owner attach stays re-runnable rather than leaving a login with no way in.
        await store.create_login(user_id, email)
        try:
            raw_invite = await service.mint_invite(user_id)
        except Exception:
            await store.delete(user_id)
            raise
        return LoginAttachment(
            attached=False,
            invite_token=raw_invite,
            login_path=service.invite_login_path(raw_invite),
        )

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        """Delete the session for ``token``; returns ``None`` when the token is not ours to revoke.

        A local login has no identity-provider session behind it, so a revocation carries no
        end-session URL.
        """
        if not is_session_token(token) or not accounts_store_configured():
            # Not ours — the logout dispatcher moves on.
            return None
        deleted = await service.sessions_store().delete(session_token_hash(token))
        return SessionRevocation() if deleted else None

    def readiness_targets(self) -> tuple[ReadinessTarget, ...]:
        """The provider's backing stores probed by the readiness check: its Postgres and its Redis; none while off."""
        if not accounts_store_configured():
            return ()
        # Both backing stores: the plugin's own Postgres and its own login-throttle Redis.
        return (
            ReadinessTarget("accounts", PostgresClient, component_store_settings(COMPONENT)),
            ReadinessTarget("accounts", RedisClient, accounts_settings().redis),
        )


def _member_row_actions(row: Mapping[str, Any], roles: Mapping[str, str | None]) -> Sequence[str]:
    """The actions on member ``row``: a login link among them for a user with no password whose principal stands.

    ``roles`` holds the role of each such user's standing principal.
    """
    if not row["has_password"] and row["user_id"] in roles:
        return member_actions.NO_PASSWORD_ROW_ACTIONS
    return member_actions.MEMBER_ROW_ACTIONS


def _member_entry(row: Mapping[str, Any], actions: Sequence[str]) -> MemberEntry:
    """The member row of user ``row``, offering ``actions``."""
    return MemberEntry(
        id=row["user_id"],
        email=row["email"],
        created_at=row["created_at"],
        principal_ids=[row["user_id"]],
        actions=list(actions),
    )


# One call registers the factory in both the accounts and identity registries
# under the same name — an accounts provider answers its own session tokens.
register_accounts_provider("accounts-postgres", PostgresAccountsProvider)
