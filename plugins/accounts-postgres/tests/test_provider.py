"""PostgresAccountsProvider behavior against the in-memory store fakes."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from tai42_contract.access_control.identity import AuthIdentity
from tai42_contract.accounts import FormMethod, InviteCredential, PasswordCredential, SessionRevocation
from tai42_contract.accounts.errors import LoginAttachError
from tai42_kit.access_control.registry import get_identity_provider_factory
from tai42_kit.accounts.registry import get_accounts_provider_factory
from tai42_kit.accounts.sessions import new_session_token, session_token_hash
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient

from tai42_accounts_postgres import provider as provider_module
from tai42_accounts_postgres import service
from tai42_accounts_postgres.provider import PostgresAccountsProvider
from tai42_accounts_postgres.settings import accounts_settings
from tai42_accounts_postgres.stores import EmailTakenError, LoginExistsError

from .conftest import FakeProviderSettings, future, past


def _provider(redis=None, admin=None) -> PostgresAccountsProvider:
    return PostgresAccountsProvider(FakeProviderSettings(redis=redis, admin=admin))


def _seed_user(users, sessions, *, disabled=False, last_seen=None, absolute=None) -> str:
    users.rows["usr-1"] = {
        "user_id": "usr-1",
        "email": "a@b.c",
        "password_hash": "hash",
        "disabled": disabled,
        "created_at": future(0),
    }
    raw = new_session_token()
    th = session_token_hash(raw)
    sessions.rows[th] = {
        "user_id": "usr-1",
        "last_seen_at": last_seen if last_seen is not None else future(0),
        "absolute_expires_at": absolute if absolute is not None else future(),
    }
    return raw


# -- registration ---------------------------------------------------------------


def test_registered_in_both_registries():
    assert get_accounts_provider_factory("accounts-postgres") is PostgresAccountsProvider
    assert get_identity_provider_factory("accounts-postgres") is PostgresAccountsProvider


def test_display_name_is_the_providers_own_name():
    assert _provider().display_name() == "Postgres"


# -- validate_token -------------------------------------------------------------


async def test_validate_token_prefix_rejects_without_db(monkeypatch):
    class Boom:
        async def resolve(self, token_hash):
            raise AssertionError("must not hit the store for a non-session token")

    monkeypatch.setattr(service, "sessions_store", lambda: Boom())
    assert await _provider().validate_token("sk-not-a-session") is None


async def test_validate_token_unknown_returns_none(monkeypatch, users_store, sessions_store):
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    assert await _provider().validate_token("tai-sess-nope") is None


async def test_validate_token_happy_returns_identity_and_touches(monkeypatch, users_store, sessions_store):
    raw = _seed_user(users_store, sessions_store, last_seen=past(120))
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    th = session_token_hash(raw)
    before = sessions_store.rows[th]["last_seen_at"]
    identity = await _provider().validate_token(raw)
    assert isinstance(identity, AuthIdentity)
    assert identity.user_id == "usr-1"
    assert identity.claims == {"email": "a@b.c", "kind": "session"}
    # last_seen was >60s stale, so it was touched forward.
    assert sessions_store.rows[th]["last_seen_at"] > before


async def test_validate_token_fresh_is_not_touched(monkeypatch, users_store, sessions_store):
    raw = _seed_user(users_store, sessions_store, last_seen=past(5))
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    th = session_token_hash(raw)
    before = sessions_store.rows[th]["last_seen_at"]
    await _provider().validate_token(raw)
    assert sessions_store.rows[th]["last_seen_at"] == before


async def test_validate_token_disabled_returns_none_and_keeps_row(monkeypatch, users_store, sessions_store, caplog):
    raw = _seed_user(users_store, sessions_store, disabled=True)
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    th = session_token_hash(raw)
    with caplog.at_level("INFO"):
        assert await _provider().validate_token(raw) is None
    assert th in sessions_store.rows  # left for a possible re-enable
    assert "disabled user usr-1" in caplog.text


async def test_validate_token_absolute_expired_deletes(monkeypatch, users_store, sessions_store):
    raw = _seed_user(users_store, sessions_store, absolute=past(10))
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    th = session_token_hash(raw)
    assert await _provider().validate_token(raw) is None
    assert th not in sessions_store.rows


async def test_validate_token_idle_expired_deletes(monkeypatch, users_store, sessions_store):
    raw = _seed_user(users_store, sessions_store, last_seen=past(accounts_settings().session_idle_seconds + 10))
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    th = session_token_hash(raw)
    assert await _provider().validate_token(raw) is None
    assert th not in sessions_store.rows


async def test_validate_token_store_error_raises(monkeypatch, sessions_store):
    async def boom(token_hash):
        raise RuntimeError("pg down")

    sessions_store.resolve = boom
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    with pytest.raises(RuntimeError, match="pg down"):
        await _provider().validate_token("tai-sess-x")


# -- attach_login ---------------------------------------------------------------


async def test_attach_login_password_sets_login(wire):
    result = await _provider().attach_login(
        "usr-owner", credential=PasswordCredential(email="Owner@X.Y", password="owner-password")
    )
    assert result.attached is True
    assert result.invite_token is None
    assert result.login_path is None
    row = wire.users.rows["usr-owner"]
    assert row["email"] == "owner@x.y"  # normalized before storage
    assert row["password_hash"] is not None


async def test_attach_login_invite_mints_link(wire):
    result = await _provider().attach_login("usr-owner", credential=InviteCredential(email="owner@x.y"))
    assert result.attached is False
    token = result.invite_token
    assert token is not None
    assert token.startswith("tai-inv-")
    assert result.login_path == f"/login?invite={token}"
    row = wire.users.rows["usr-owner"]
    assert row["password_hash"] is None  # password set later, on invite accept
    assert service.invite_token_hash(token) in wire.invites.rows


async def test_attach_login_existing_login_raises(wire):
    wire.users.rows["usr-owner"] = {
        "user_id": "usr-owner",
        "email": "other@x.y",
        "password_hash": "h",
        "disabled": False,
        "created_at": future(0),
    }
    with pytest.raises(LoginExistsError):
        await _provider().attach_login(
            "usr-owner", credential=PasswordCredential(email="new@x.y", password="owner-password")
        )


async def test_attach_login_email_taken_raises(wire):
    wire.users.rows["usr-other"] = {
        "user_id": "usr-other",
        "email": "taken@x.y",
        "password_hash": "h",
        "disabled": False,
        "created_at": future(0),
    }
    with pytest.raises(EmailTakenError):
        await _provider().attach_login(
            "usr-owner", credential=PasswordCredential(email="taken@x.y", password="owner-password")
        )


async def test_attach_login_password_too_short_raises(wire):
    with pytest.raises(LoginAttachError, match="Password must be at least 10 characters"):
        await _provider().attach_login("usr-owner", credential=PasswordCredential(email="owner@x.y", password="short"))
    # Nothing was written — the length guard runs before the login row is created.
    assert wire.users.rows == {}


async def test_attach_login_invite_mint_failure_rolls_back_login(wire, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("invite boom")

    monkeypatch.setattr(wire.invites, "create", boom)
    with pytest.raises(RuntimeError, match="invite boom"):
        await _provider().attach_login("usr-owner", credential=InviteCredential(email="owner@x.y"))
    # The just-created login row was dropped, so the owner attach stays re-runnable.
    assert wire.users.rows == {}


@pytest.mark.parametrize(
    "credential",
    [InviteCredential(email=" "), PasswordCredential(email=" ", password="owner-password")],
)
async def test_attach_login_blank_email_raises(wire, credential):
    with pytest.raises(LoginAttachError, match="email is blank"):
        await _provider().attach_login("usr-owner", credential=credential)
    assert wire.users.rows == {}


# -- has_login ------------------------------------------------------------------


async def test_has_login_true_after_attach(wire):
    await _provider().attach_login(
        "usr-owner", credential=PasswordCredential(email="owner@x.y", password="owner-password")
    )
    assert await _provider().has_login("usr-owner") is True


async def test_has_login_false_when_no_row(wire):
    assert await _provider().has_login("nobody") is False


# -- list_members ---------------------------------------------------------------


def _seed_login(wire, user_id: str, *, email: str, password_hash: str | None, role: str | None = "editor") -> None:
    """A login row plus its platform principal's role in the services fake."""
    wire.users.rows[user_id] = {
        "user_id": user_id,
        "email": email,
        "password_hash": password_hash,
        "disabled": False,
        "created_at": future(0),
    }
    wire.admin.roles[user_id] = role


def _listing_provider(wire) -> PostgresAccountsProvider:
    return PostgresAccountsProvider(wire.settings)


async def test_list_members_empty_lists_nothing(wire):
    listing = await _listing_provider(wire).list_members()
    assert listing.members == []
    assert listing.invites == []


async def test_list_members_partitions_active_members_and_open_invites(wire):
    _seed_login(wire, "usr-active", email="a@x.test", password_hash="hash", role="admin")
    _seed_login(wire, "usr-pending", email="p@x.test", password_hash=None, role="viewer")
    exp = future(3600)
    wire.invites.rows["th-1"] = {"user_id": "usr-pending", "expires_at": exp, "consumed_at": None}

    listing = await _listing_provider(wire).list_members()

    assert [(m.id, m.email, m.principal_ids) for m in listing.members] == [("usr-active", "a@x.test", ["usr-active"])]
    assert [(i.id, i.email, i.role) for i in listing.invites] == [("usr-pending", "p@x.test", "viewer")]
    assert listing.invites[0].expires_at == exp
    # One batch read of every invited user's role; a member's role is the platform's to join.
    assert [call for call in wire.admin.calls if call[0] == "principal_roles"] == [
        ("principal_roles", ("usr-pending",))
    ]


async def test_list_members_invite_role_not_from_a_template_is_none(wire):
    _seed_login(wire, "usr-direct", email="d@x.test", password_hash=None, role=None)
    wire.invites.rows["th-1"] = {"user_id": "usr-direct", "expires_at": future(3600), "consumed_at": None}
    listing = await _listing_provider(wire).list_members()
    assert [(i.id, i.role) for i in listing.invites] == [("usr-direct", None)]


async def test_list_members_invited_user_without_a_principal_is_a_member_to_remove(wire):
    _seed_login(wire, "usr-orphan", email="o@x.test", password_hash=None)
    wire.invites.rows["th-1"] = {"user_id": "usr-orphan", "expires_at": future(3600), "consumed_at": None}
    del wire.admin.roles["usr-orphan"]

    listing = await _listing_provider(wire).list_members()

    assert [(m.id, m.actions) for m in listing.members] == [("usr-orphan", ["update_member", "remove_member"])]
    assert listing.invites == []


async def test_list_members_consumed_invite_user_is_a_member_not_dropped(wire):
    # A password-less user whose invite was consumed (a half-finished acceptance) has no
    # OPEN invite, so it is listed as a member rather than vanishing from both lists.
    _seed_login(wire, "usr-edge", email="e@x.test", password_hash=None)
    wire.invites.rows["th-1"] = {"user_id": "usr-edge", "expires_at": future(3600), "consumed_at": future(0)}

    listing = await _listing_provider(wire).list_members()

    assert [m.id for m in listing.members] == ["usr-edge"]
    assert listing.invites == []


async def test_list_members_expired_open_invite_is_still_listed(wire):
    _seed_login(wire, "usr-pending", email="p@x.test", password_hash=None)
    wire.invites.rows["th-1"] = {"user_id": "usr-pending", "expires_at": past(10), "consumed_at": None}

    listing = await _listing_provider(wire).list_members()

    assert listing.members == []
    assert [i.id for i in listing.invites] == ["usr-pending"]


# -- revoke_session -------------------------------------------------------------


async def test_revoke_session_variants(monkeypatch, users_store, sessions_store):
    raw = _seed_user(users_store, sessions_store)
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    provider = _provider()
    assert await provider.revoke_session("sk-foreign") is None
    assert await provider.revoke_session("tai-sess-unknown") is None
    # A local login has no identity-provider session to end.
    assert await provider.revoke_session(raw) == SessionRevocation(end_session_url=None)


async def test_revoke_session_store_error_raises(monkeypatch, sessions_store):
    async def boom(token_hash):
        raise RuntimeError("pg down")

    sessions_store.delete = boom
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    with pytest.raises(RuntimeError, match="pg down"):
        await _provider().revoke_session("tai-sess-x")


# -- login_methods --------------------------------------------------------------


def test_login_methods_declares_password_and_invite():
    methods = [m for m in _provider().login_methods() if isinstance(m, FormMethod)]
    by_purpose = {m.purpose: m for m in methods}
    assert set(by_purpose) == {"login", "invite"}
    assert by_purpose["login"].submit_path == "/api/login/password"
    assert by_purpose["invite"].submit_path == "/api/login/invite/accept"


def test_login_methods_submit_path_follows_remapped_mount_base(monkeypatch):
    # An operator-remapped login route base moves the submit paths; each resolves
    # through the router's captured mount, not a hardcoded default.
    from tai42_accounts_postgres import routes_login

    monkeypatch.setattr(routes_login, "_MOUNT_BASE", "/api/sign-in")
    methods = [m for m in _provider().login_methods() if isinstance(m, FormMethod)]
    by_purpose = {m.purpose: m for m in methods}
    assert by_purpose["login"].submit_path == "/api/sign-in/password"
    assert by_purpose["invite"].submit_path == "/api/sign-in/invite/accept"


def test_password_route_declares_self_service():
    # The one self-service route under the admin-gated users surface declares the flag the
    # platform carves into the default editor/viewer reach — the platform names no route.
    importlib.import_module("tai42_accounts_postgres.routes_users")

    from .conftest import _FakeHttp

    assert _FakeHttp.registrations["/users/me/password"]["self_service"] is True


# -- without the accounts database ----------------------------------------------


@pytest.fixture
def no_database(monkeypatch):
    """The accounts database has no password, and the stores are the plugin's own."""
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD")


@pytest.mark.usefixtures("no_database")
async def test_without_a_database_no_login_method_is_offered_and_the_listing_is_empty():
    provider = _provider()
    assert provider.login_methods() == []
    listing = await provider.list_members()
    assert (listing.members, listing.invites) == ([], [])


@pytest.mark.usefixtures("no_database")
async def test_without_a_database_the_provider_claims_nobody_and_no_session():
    provider = _provider()
    token = new_session_token()
    assert await provider.member_of("usr-1") is None
    assert await provider.has_login("usr-1") is False
    assert await provider.validate_token(token) is None
    assert await provider.revoke_session(token) is None
    assert provider.readiness_targets() == ()


@pytest.mark.usefixtures("no_database")
async def test_without_a_database_attaching_a_login_is_refused():
    with pytest.raises(LoginAttachError, match="accounts database is not configured"):
        await _provider().attach_login("usr-owner", credential=InviteCredential(email="owner@x.y"))


def test_readiness_targets_names_both_stores(monkeypatch):
    redis_settings = object()
    # The Redis target is the plugin's OWN login-throttle connection, not an injected one.
    monkeypatch.setattr(provider_module, "accounts_settings", lambda: SimpleNamespace(redis=redis_settings))
    provider = _provider()
    pg_target, redis_target = provider.readiness_targets()
    assert pg_target.name == "accounts"
    assert pg_target.client is PostgresClient
    assert redis_target.name == "accounts"
    assert redis_target.client is RedisClient
    assert redis_target.settings is redis_settings
