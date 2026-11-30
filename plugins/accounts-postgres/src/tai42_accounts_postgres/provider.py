"""``PostgresAccountsProvider`` — session-token validation, login methods, login attachment.

Storage is the plugin's own Postgres schema; login throttling lives in the injected
Redis. Registered at import. As a :class:`LoginAttachingProvider` it can attach the
owner's login for the platform setup door.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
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
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import component_store_settings

from tai42_accounts_postgres import member_actions, service
from tai42_accounts_postgres.db import COMPONENT
from tai42_accounts_postgres.hashing import hash_password_async
from tai42_accounts_postgres.settings import accounts_settings

if TYPE_CHECKING:
    from collections.abc import Mapping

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
        if not token.startswith(service.SESSION_TOKEN_PREFIX):
            return None

        token_hash = service.token_hash(token)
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
        """The login methods the sign-in UI renders: password sign-in and invite acceptance."""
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

        A user awaiting an open (unconsumed) invitation is an INVITE, carrying that
        invitation's expiry; every other user is a MEMBER. The two lists are disjoint and
        total — each user appears exactly once, so a user in any anomalous in-between state
        is shown as a member rather than dropped. Store errors propagate (fail loud).

        Each member carries the platform principal id it holds (this provider provisions one
        principal per user, keyed by ``user_id``) so the Members aggregator joins the
        access-control ``disabled`` state and the role from the platform's own records; the
        provider reports neither (``users.disabled`` stays this plugin's private
        bookkeeping). Each invite's role is the one its principal holds, read for every
        invited user in one ``principal_roles`` call; an invited user with no principal
        raises (fail loud). Each row names the provider's own action ids that apply to it.
        """
        rows = await service.users_store().list()
        open_invites = await service.invites_store().list_open()
        invited_ids = {row["user_id"] for row in open_invites}
        roles = await self.settings.admin.principal_roles([row["user_id"] for row in open_invites])
        members = [_member_entry(row, invited=False) for row in rows if row["user_id"] not in invited_ids]
        invites = [
            InviteEntry(
                id=row["user_id"],
                email=row["email"],
                role=_principal_role(roles, row["user_id"]),
                created_at=row["created_at"],
                expires_at=row["expires_at"],
                actions=list(member_actions.INVITE_ROW_ACTIONS),
            )
            for row in open_invites
        ]
        return MemberListing(members=members, invites=invites)

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        """The user holding ``principal_id`` (this provider's one principal per user, its ``user_id``), or ``None``.

        The user's own row, read once, as a :class:`MemberEntry`: a member exactly as
        :meth:`list_members` lists it; a user awaiting an open invitation, whom
        :meth:`list_members` gives only as an :class:`InviteEntry`, as a member row carrying
        that invitation's actions. A store error propagates (fail loud).
        """
        row = await service.users_store().get_member(principal_id)
        if row is None:
            return None
        return _member_entry(row, invited=row["invited"])

    def member_actions(self) -> list[MemberAction]:
        """Declare this provider's member-admin actions (static metadata)."""
        return member_actions.declare_member_actions()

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
        return await service.users_store().get_by_user_id(user_id) is not None

    async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
        """Attach the owner's interactive login to the EXISTING principal ``user_id``.

        Called by the platform setup door once the owner principal is created. A
        :class:`PasswordCredential` sets the password now and returns ``attached=True``;
        an :class:`InviteCredential` leaves the password unset and returns the one-time
        invite link on the attachment. Either way the ``accounts_users`` login row is
        created for the owner. A too-short
        password raises :class:`~tai42_contract.accounts.errors.LoginAttachError`; a login
        already existing for the principal or a taken email raises
        :class:`~tai42_contract.accounts.errors.LoginConflictError` (through the store's
        :class:`LoginExistsError`/:class:`EmailTakenError`) — the setup door surfaces the
        failure and stays retriable.
        """
        email = service.normalize_email(credential.email)
        store = service.users_store()
        if credential.kind == "password":
            if len(credential.password) < service.PASSWORD_MIN_LENGTH:
                raise LoginAttachError(f"password must be at least {service.PASSWORD_MIN_LENGTH} characters")
            password_hash = await hash_password_async(credential.password)
            await store.create_login(user_id, email, password_hash)
            return LoginAttachment(attached=True)

        # An invite credential: create the password-less login row, then mint the
        # one-time invite. If the invite mint fails, drop the just-created row so the
        # owner attach stays re-runnable rather than leaving a login with no way in.
        await store.create_login(user_id, email)
        try:
            raw_invite = service.new_invite_token()
            expires_at = datetime.now(UTC) + timedelta(seconds=accounts_settings().invite_ttl_seconds)
            await service.invites_store().create(service.token_hash(raw_invite), user_id, expires_at)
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
        if not token.startswith(service.SESSION_TOKEN_PREFIX):
            # Not ours — the logout dispatcher moves on.
            return None
        deleted = await service.sessions_store().delete(service.token_hash(token))
        return SessionRevocation() if deleted else None

    def readiness_targets(self) -> tuple[ReadinessTarget, ReadinessTarget]:
        """The provider's backing stores probed by the readiness check: its Postgres and its Redis."""
        # Both backing stores: the plugin's own Postgres and its own login-throttle Redis.
        return (
            ReadinessTarget("accounts", PostgresClient, component_store_settings(COMPONENT)),
            ReadinessTarget("accounts", RedisClient, accounts_settings().redis),
        )


def _member_entry(row: Mapping[str, Any], *, invited: bool) -> MemberEntry:
    """The member row of user ``row``, its actions an invite's while ``invited`` (an open invitation)."""
    actions = member_actions.INVITE_ROW_ACTIONS if invited else member_actions.MEMBER_ROW_ACTIONS
    return MemberEntry(
        id=row["user_id"],
        email=row["email"],
        created_at=row["created_at"],
        principal_ids=[row["user_id"]],
        actions=list(actions),
    )


def _principal_role(roles: Mapping[str, str | None], user_id: str) -> str | None:
    """The role ``user_id``'s principal holds, or raise when the user has no principal."""
    if user_id not in roles:
        raise RuntimeError(f"accounts user {user_id!r} has no access-control principal")
    return roles[user_id]


# One call registers the factory in both the accounts and identity registries
# under the same name — an accounts provider answers its own session tokens.
register_accounts_provider("accounts-postgres", PostgresAccountsProvider)
