"""The setup door — the one-shot, token-gated deployment initialize.

Covers the operation (creates the owner principal, applies the admin role, mints the
owner's first key owned by the owner, attaches a login when a login-attaching provider is
configured; refuses with a 409 once any added principal exists, the deployment's own not counted;
serializes concurrent setups so exactly one initializes; refuses a wrong/absent token with a 403
before revealing the initialized state; backs off a wrong-token flood per IP; refuses with a 501
when the gate is off or no mint provider is configured; ``TAI_SETUP_OPEN`` skips the gate;
compensates a failure past the owner-create) and the gate lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
import sys

import pytest
from fakeredis import FakeAsyncRedis
from pydantic import BaseModel, SecretStr
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.identity import AuthIdentity
from tai42_contract.accounts import LoginAttachingProvider
from tai42_contract.accounts.errors import LoginAttachError, LoginConflictError
from tai42_contract.accounts.models import (
    LoginAttachment,
    LoginCredential,
    MemberAction,
    MemberEntry,
    MemberListing,
    PasswordCredential,
    SessionRevocation,
)
from tai42_contract.errors import CompletionOwedError
from tai42_kit.access_control import registry
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control import management, policy_version, principal_lifecycle, role_surface
from tai42_skeleton.access_control import roles as roles_module
from tai42_skeleton.access_control import setup_gate as setup_gate_mod
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.policy_store import AcPolicyStore, ac_policy_store
from tai42_skeleton.access_control.settings import access_control_settings, setup_settings
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.operations import setup as setup_ops
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, ForbiddenError, NotSupportedError
from tai42_skeleton.operations.setup import setup_deployment
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.no_identity_provider import NoIdentityProvider
from .conftest import SETUP_TOKEN, FakeAccessControlPg, FakeRedis, SpyApiKeyProvider, install_access_control_redis


class _FakeLoginAttaching(LoginAttachingProvider):
    def __init__(self, attachment: LoginAttachment) -> None:
        self._attachment = attachment
        self.calls: list[tuple[str, LoginCredential]] = []

    def login_methods(self):  # pragma: no cover - unused here
        return []

    async def validate_token(self, token: str) -> AuthIdentity | None:  # pragma: no cover - unused here
        return None

    async def revoke_session(self, token: str) -> SessionRevocation | None:  # pragma: no cover - unused here
        return None

    async def list_members(self) -> MemberListing:  # pragma: no cover - unused here
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:  # pragma: no cover - unused here
        return None

    def display_name(self) -> str:
        return "Alpha"

    def member_actions(self) -> list[MemberAction]:  # pragma: no cover - unused here
        return []

    async def invoke_member_action(  # pragma: no cover - unused here
        self, action_id: str, *, target: str | None, payload: BaseModel
    ) -> BaseModel:
        raise ValueError(action_id)

    async def has_login(self, user_id: str) -> bool:  # pragma: no cover - unused here
        return False

    async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
        self.calls.append((user_id, credential))
        return self._attachment


class _RaisingLoginAttaching(LoginAttachingProvider):
    """A login-attaching provider whose ``attach_login`` raises a contract attach error,
    modelling a too-short password (``LoginAttachError``) or a login/email collision
    (``LoginConflictError``)."""

    def __init__(self, error: LoginAttachError) -> None:
        self._error = error

    def login_methods(self):  # pragma: no cover - unused here
        return []

    async def validate_token(self, token: str) -> AuthIdentity | None:  # pragma: no cover - unused here
        return None

    async def revoke_session(self, token: str) -> SessionRevocation | None:  # pragma: no cover - unused here
        return None

    async def list_members(self) -> MemberListing:  # pragma: no cover - unused here
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:  # pragma: no cover - unused here
        return None

    def display_name(self) -> str:
        return "Alpha"

    def member_actions(self) -> list[MemberAction]:  # pragma: no cover - unused here
        return []

    async def invoke_member_action(  # pragma: no cover - unused here
        self, action_id: str, *, target: str | None, payload: BaseModel
    ) -> BaseModel:
        raise ValueError(action_id)

    async def has_login(self, user_id: str) -> bool:  # pragma: no cover - unused here
        return False

    async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
        raise self._error


@pytest.fixture
def setup_redis(monkeypatch: pytest.MonkeyPatch) -> FakeAsyncRedis:
    """The AC Redis the gate's throttle counters and mint mutex live on, configured, its scripts run as Lua.

    A configured deployment has ``redis_url`` set (the door's serviceability requires it);
    the transport itself is faked through ``client_ctx``.
    """
    gate = FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(setup_gate_mod, "client_ctx", client_ctx_yielding(gate))
    install_access_control_redis(monkeypatch, FakeRedis(strings={}))
    monkeypatch.setattr(access_control_settings().redis, "redis_url", "redis://ac-redis")
    return gate


@pytest.fixture
def role_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record ``apply_role`` calls without the versioned role store."""
    calls: list[tuple[str, str]] = []

    async def _apply(user_id: str, role: str) -> None:
        calls.append((user_id, role))

    monkeypatch.setattr(setup_ops, "apply_role", _apply)
    return calls


class _FailingBumps:
    """``bump_policy_version`` refused by a store that is down for the next ``left`` calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.left = 0
        self._bump = policy_version.bump_policy_version
        monkeypatch.setattr(policy_version, "bump_policy_version", self._call)

    async def _call(self) -> None:
        if self.left:
            self.left -= 1
            raise ConnectionError("redis down")
        await self._bump()


@pytest.fixture
def failing_bumps(monkeypatch: pytest.MonkeyPatch) -> _FailingBumps:
    return _FailingBumps(monkeypatch)


@pytest.fixture(autouse=True)
def _no_login_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default: no login-attaching provider is active (a keys-only deployment)."""
    monkeypatch.setattr(setup_ops, "active_login_attaching_provider", lambda: None)


async def test_setup_creates_owner_principal_key_and_role(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    assert await access_control_store().any_added_principal_exists() is False
    result = await setup_deployment(
        setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", key_user_id="owner-key"
    )
    assert result["owner_user_id"] == "owner"
    assert result["key_user_id"] == "owner-key"
    assert result["api_key"] == "sk-owner-key"
    assert result["key_fingerprint"]
    assert result["login_attached"] is False
    # The owner principal is a human, created by the setup door (created_by NULL).
    owner = pg.principal("owner")
    assert owner["kind"] == "human"
    assert owner["display_name"] == "Owner"
    assert owner["created_by"] is None
    # The admin role was applied to the owner.
    assert role_spy == [("owner", roles_module.RESERVED_ADMIN_ROLE)]
    # The owner's key is minted owned by the owner (both homes).
    assert provider.provision_owners["owner-key"] == "owner"
    assert pg.policy_body("owner-key")["policy_data"][OWNER_USER_ID_CLAIM] == "owner"
    assert pg.policy_body("owner-key")["policy_data"][KEY_FINGERPRINT_CLAIM] == result["key_fingerprint"]
    assert await access_control_store().any_added_principal_exists() is True


async def test_setup_records_the_first_key_as_version_1_of_its_history(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", key_user_id="owner-key")
    (version,) = await ac_policy_store().list_versions("owner-key")
    assert version.version == 1
    assert version.body == pg.policy_body("owner-key")


async def test_setup_whose_key_history_write_fails_is_undone(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(store: AcPolicyStore, user_id: str, body: dict) -> bool:
        raise ConnectionError("history down")

    monkeypatch.setattr(AcPolicyStore, "write", down)
    with pytest.raises(ConnectionError, match="history down"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", key_user_id="owner-key")
    assert pg.principal("owner") is None
    assert pg.policy("owner-key") is None
    assert provider.identities == {}


async def test_setup_initializes_a_deployment_holding_its_own_principal(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    await role_surface.seed_default_roles()
    await principal_lifecycle.seed_deployment_principal(roles_module.EDITOR_ROLE)

    result = await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner")

    assert result["owner_user_id"] == "owner"
    assert pg.principal("owner") is not None
    assert role_spy == [("owner", roles_module.RESERVED_ADMIN_ROLE)]


async def test_setup_mints_ids_when_absent(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    result = await setup_deployment(setup_token=SETUP_TOKEN, owner_display_name="Owner")
    assert result["owner_user_id"].startswith("usr-")
    assert result["key_user_id"] == f"{result['owner_user_id']}-key"
    assert pg.principal(result["owner_user_id"]) is not None


async def test_setup_with_the_deployment_id_as_owner_is_refused(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    with pytest.raises(ConflictError) as exc:
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="deployment", owner_display_name="Owner")
    assert exc.value.message == "principal id 'deployment' is the deployment's own; choose another id"
    assert pg.principal("deployment") is None
    assert provider.identities == {}
    assert role_spy == []


async def test_setup_with_an_owner_in_the_platform_s_provenance_namespace_is_refused(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    with pytest.raises(ConflictError) as exc:
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="system:cancel", owner_display_name="Owner")
    assert exc.value.message == "user id 'system:cancel' lies in the platform's reserved 'system:' namespace"
    assert pg.principal("system:cancel") is None
    assert provider.identities == {}
    assert role_spy == []


async def test_setup_with_a_key_in_the_platform_s_provenance_namespace_is_refused_and_compensated(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    with pytest.raises(ConflictError) as exc:
        await setup_deployment(
            setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", key_user_id="system:cancel"
        )
    assert exc.value.message == "user id 'system:cancel' lies in the platform's reserved 'system:' namespace"
    assert pg.principal("owner") is None
    assert pg.principal("system:cancel") is None
    assert "system:cancel" not in provider.provision_owners


async def test_setup_409_once_a_principal_exists(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    pg.add_principal("someone", kind="human", display_name="Someone")
    with pytest.raises(ConflictError, match="Already initialized"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner")
    # Nothing minted for the refused owner.
    assert provider.identities == {}
    assert pg.principal("owner") is None


async def test_setup_wrong_token_is_403(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    with pytest.raises(ForbiddenError, match="Forbidden"):
        await setup_deployment(setup_token="nope", owner_user_id="owner", owner_display_name="Owner")
    assert provider.identities == {}
    assert pg.principal("owner") is None


async def test_setup_absent_token_is_403(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    with pytest.raises(ForbiddenError, match="Forbidden"):
        await setup_deployment(setup_token="", owner_user_id="owner", owner_display_name="Owner")
    assert provider.identities == {}


async def test_setup_wrong_token_flood_backs_off_per_ip(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(access_control_settings(), "setup_throttle_threshold", 2)
    ip = "203.0.113.7"
    for _ in range(3):
        with pytest.raises(ForbiddenError):
            await setup_deployment(setup_token="wrong", owner_display_name="Owner", client_ip=ip)
    assert await setup_gate_mod.setup_throttle_locked(ip) is True
    # While locked, even the CORRECT token is refused WITHOUT minting (no oracle, no bypass).
    with pytest.raises(ForbiddenError):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_display_name="Owner", client_ip=ip)
    assert provider.identities == {}
    # A different IP is unaffected and can still initialize.
    result = await setup_deployment(setup_token=SETUP_TOKEN, owner_display_name="Owner", client_ip="198.51.100.9")
    assert result["api_key"].startswith("sk-")


async def test_wrong_tokens_arriving_together_each_count_and_lock_the_address(
    setup_redis: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = access_control_settings()
    monkeypatch.setattr(settings, "setup_throttle_threshold", 3)
    ip = "203.0.113.7"
    await asyncio.gather(*(setup_gate_mod.record_setup_failure(ip) for _ in range(8)))
    assert await setup_redis.get(f"{settings.setup_throttle_fail_prefix}{ip}") == "8"
    assert await setup_redis.ttl(f"{settings.setup_throttle_fail_prefix}{ip}") == settings.setup_throttle_cap_seconds
    assert await setup_gate_mod.setup_throttle_locked(ip) is True
    # The lock is the eighth failure's: four doublings of one second.
    assert await setup_redis.ttl(f"{settings.setup_throttle_lock_prefix}{ip}") == 16


async def test_the_lockout_grows_no_longer_than_its_cap(
    setup_redis: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = access_control_settings()
    ip = "203.0.113.7"
    await setup_redis.set(f"{settings.setup_throttle_fail_prefix}{ip}", "5000")
    await setup_gate_mod.record_setup_failure(ip)
    lock_ttl = await setup_redis.ttl(f"{settings.setup_throttle_lock_prefix}{ip}")
    assert lock_ttl == settings.setup_throttle_cap_seconds


@pytest.mark.parametrize("presented", ["jeton-\u00e9", "\ud800"])
async def test_a_wrong_token_of_any_character_is_403(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    presented: str,
) -> None:
    with pytest.raises(ForbiddenError, match="Forbidden"):
        await setup_deployment(setup_token=presented, owner_user_id="owner", owner_display_name="Owner")
    assert pg.principal("owner") is None


async def test_a_token_with_a_non_ascii_letter_opens_the_gate(
    setup_redis: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup_settings(), "token", SecretStr("jeton-\u00e9"))
    assert await setup_gate_mod.verify_setup_token("jeton-\u00e9") is True
    assert await setup_gate_mod.verify_setup_token("jeton-e") is False


async def test_setup_open_bypasses_the_token(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(access_control_settings(), "enable", True)
    monkeypatch.setattr(setup_settings(), "open", True)
    result = await setup_deployment(setup_token="anything", owner_user_id="owner", owner_display_name="Owner")
    assert result["owner_user_id"] == "owner"


@pytest.mark.parametrize(("initialised", "warned"), [(False, True), (True, False)])
async def test_an_open_setup_door_is_warned_of_at_boot_until_the_deployment_is_initialised(
    initialised: bool, warned: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(access_control_settings(), "enable", True)
    monkeypatch.setattr(setup_settings(), "open", True)

    async def any_added_principal_exists() -> bool:
        return initialised

    monkeypatch.setattr(management, "any_added_principal_exists", any_added_principal_exists)
    with caplog.at_level(logging.WARNING, logger=setup_gate_mod.__name__):
        await setup_gate_mod.ensure_setup_token()
    assert any("TAI_SETUP_OPEN is set" in record.getMessage() for record in caplog.records) is warned


async def test_an_open_setup_door_whose_initialised_read_fails_logs_the_fault_and_is_warned_of(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(access_control_settings(), "enable", True)
    monkeypatch.setattr(setup_settings(), "open", True)
    down = ConnectionError("the access-control store is down")

    async def store_down() -> bool:
        raise down

    monkeypatch.setattr(management, "any_added_principal_exists", store_down)
    with caplog.at_level(logging.WARNING, logger=setup_gate_mod.__name__):
        await setup_gate_mod.ensure_setup_token()
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert [record.exc_info[1] for record in warnings if record.exc_info is not None] == [down]
    assert any("TAI_SETUP_OPEN is set" in record.getMessage() for record in warnings)


async def test_setup_refused_when_gate_is_off(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(access_control_settings(), "enable", False)
    monkeypatch.setattr(setup_settings(), "token", SecretStr(SETUP_TOKEN))
    with pytest.raises(NotSupportedError, match="access-controlled installs only"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_display_name="Owner")
    assert provider.identities == {}


async def test_setup_refused_without_a_mint_provider(
    pg: FakeAccessControlPg,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tai42_kit.settings import reset_all_settings

    registry.register_identity_provider("validator", lambda _s: NoIdentityProvider())
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["validator"]')
    reset_all_settings()
    monkeypatch.setattr(access_control_settings(), "enable", True)
    monkeypatch.setattr(setup_settings(), "token", SecretStr(SETUP_TOKEN))
    try:
        with pytest.raises(NotSupportedError, match="no configured identity provider"):
            await setup_deployment(setup_token=SETUP_TOKEN, owner_display_name="Owner")
    finally:
        reset_all_settings()


async def test_setup_refused_when_the_access_control_redis_is_unset(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, operator_token: None, role_spy
) -> None:
    # Access control on and a key-minting provider present, but no AC Redis configured
    # (``redis_url`` unset): the door refuses cleanly with a 501 before reaching for the
    # absent Redis, never a 500 on a client error. No ``setup_redis`` fixture here — that is
    # what leaves ``redis_url`` unset.
    with pytest.raises(NotSupportedError, match="access-control Redis is not configured"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_display_name="Owner")
    assert provider.identities == {}
    assert pg.principal("owner") is None


async def test_setup_attaches_a_login_when_a_provider_is_present(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attaching = _FakeLoginAttaching(
        LoginAttachment(attached=True, invite_token="inv-1", login_path="/login#invite=inv-1")
    )
    monkeypatch.setattr(setup_ops, "active_login_attaching_provider", lambda: attaching)
    cred = PasswordCredential(email="owner@example.com", password="s3cret")
    result = await setup_deployment(
        setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", login=cred
    )
    assert result["login_attached"] is True
    assert result["invite_token"] == "inv-1"
    assert result["login_path"] == "/login#invite=inv-1"
    assert attaching.calls == [("owner", cred)]


async def test_setup_bad_login_credential_is_400_and_compensated(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attaching = _RaisingLoginAttaching(LoginAttachError("password must be at least 8 characters"))
    monkeypatch.setattr(setup_ops, "active_login_attaching_provider", lambda: attaching)
    cred = PasswordCredential(email="owner@example.com", password="short")
    with pytest.raises(BadRequestError, match="password must be at least"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", login=cred)
    # Compensated so setup stays retriable: no principal, no policy, no key.
    assert pg.principal("owner") is None
    assert pg.policy("owner") is None
    assert provider.identities == {}


async def test_setup_login_conflict_is_409_and_compensated(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attaching = _RaisingLoginAttaching(LoginConflictError("email already registered: 'owner@example.com'"))
    monkeypatch.setattr(setup_ops, "active_login_attaching_provider", lambda: attaching)
    cred = PasswordCredential(email="owner@example.com", password="s3cret-enough")
    with pytest.raises(ConflictError, match="already registered"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", login=cred)
    assert pg.principal("owner") is None
    assert pg.policy("owner") is None
    assert provider.identities == {}


async def test_setup_compensates_a_failure_past_the_owner_create(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(user_id: str, role: str) -> None:
        raise RuntimeError("role apply failed")

    monkeypatch.setattr(setup_ops, "apply_role", _boom)
    with pytest.raises(RuntimeError, match="role apply failed"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner")
    # The owner principal is torn down, so setup stays retriable.
    assert pg.principal("owner") is None
    assert pg.policy("owner") is None


async def test_setup_whose_bump_fails_after_the_role_is_written_tears_the_owner_down_and_claims_nothing_landed(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: store)
    await role_surface.seed_default_roles()
    held_at_the_bump: list[bool] = []

    async def down() -> None:
        held_at_the_bump.append(pg.policy("owner") is not None)
        raise ConnectionError("redis down")

    monkeypatch.setattr(policy_version, "bump_policy_version", down)
    with pytest.raises(ConnectionError, match=r"^redis down$") as raised:
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner")

    assert not isinstance(raised.value, CompletionOwedError)
    assert held_at_the_bump[0] is True
    assert pg.principal("owner") is None
    assert pg.policy("owner") is None


@pytest.mark.parametrize("failures", [1, 2, 3, sys.maxsize])
async def test_setup_whose_bump_fails_from_the_mint_on_is_undone_and_the_same_setup_again_succeeds(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    failing_bumps: _FailingBumps,
    failures: int,
) -> None:
    async def initialize() -> dict:
        return await setup_deployment(
            setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", key_user_id="owner-key"
        )

    failing_bumps.left = failures
    with pytest.raises(ConnectionError, match=r"^redis down$"):
        await initialize()
    assert pg.principal("owner") is None
    assert pg.policy("owner") is None
    # The key's row may stand until a revoke is repeated to its end; it grants nothing.
    left = pg.policy("owner-key")
    assert left is None or (not left["scopes"] and not left["condition"])

    failing_bumps.left = 0
    result = await initialize()
    assert result["api_key"] == "sk-owner-key"
    assert pg.policy_body("owner-key")["policy_data"][KEY_FINGERPRINT_CLAIM] == result["key_fingerprint"]


async def test_setup_clears_the_key_an_undo_could_not_revoke_and_mints_it_for_its_own_owner(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down() -> None:
        raise ConnectionError("redis down")

    async def bump_as_the_store_goes_down() -> None:
        monkeypatch.setattr(provider, "has_identity", down)
        await down()

    with monkeypatch.context() as outage:
        outage.setattr(policy_version, "bump_policy_version", bump_as_the_store_goes_down)
        with pytest.raises(ConnectionError, match=r"^redis down$"):
            await setup_deployment(
                setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", key_user_id="owner-key"
            )
    assert pg.principal("owner") is None
    assert pg.policy_body("owner-key")["policy_data"][OWNER_USER_ID_CLAIM] == "owner"

    monkeypatch.setattr(provider, "has_identity", SpyApiKeyProvider.has_identity.__get__(provider))
    result = await setup_deployment(
        setup_token=SETUP_TOKEN, owner_user_id="owner-2", owner_display_name="Owner", key_user_id="owner-key"
    )
    assert result["api_key"] == "sk-owner-key"
    body = pg.policy_body("owner-key")
    assert body["policy_data"][OWNER_USER_ID_CLAIM] == "owner-2"
    assert body["policy_data"][KEY_FINGERPRINT_CLAIM] == result["key_fingerprint"]
    assert provider.provision_owners["owner-key"] == "owner-2"


async def test_setup_naming_a_key_of_the_deployment_s_own_principal_is_refused_and_the_key_stands(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    pg.add_policy(
        "ops-key",
        scopes=["*"],
        policy_data={KEY_FINGERPRINT_CLAIM: "fp-1", OWNER_USER_ID_CLAIM: DEPLOYMENT_PRINCIPAL},
    )
    provider.identities["ops-key"] = "the deployment's own"

    with pytest.raises(ValueError, match="'ops-key' is already in use"):
        await setup_deployment(
            setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", key_user_id="ops-key"
        )
    assert pg.policy_body("ops-key")["policy_data"][KEY_FINGERPRINT_CLAIM] == "fp-1"
    assert provider.identities == {"ops-key": "the deployment's own"}
    assert pg.principal("owner") is None


async def test_setup_naming_one_id_for_owner_and_key_is_refused_with_nothing_written(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    provider.identities["root"] = "an earlier deployment's key"

    with pytest.raises(ConflictError) as exc:
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="root", key_user_id="root")
    assert exc.value.message == "the owner id and the key id are both 'root'; they must differ, choose another key id"
    assert provider.identities == {"root": "an earlier deployment's key"}
    assert pg.principal("root") is None
    assert pg.policy_body("root") is None
    assert role_spy == []


async def test_setup_naming_a_key_of_the_deployment_s_own_principal_as_owner_is_refused_and_the_key_stands(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse_a_key(user_id: str, role: str) -> None:
        raise ValueError(f"user id {user_id!r} is an api key's id")

    monkeypatch.setattr(setup_ops, "apply_role", refuse_a_key)
    pg.add_policy(
        "ops-key",
        scopes=["*"],
        policy_data={KEY_FINGERPRINT_CLAIM: "fp-1", OWNER_USER_ID_CLAIM: DEPLOYMENT_PRINCIPAL},
    )
    provider.identities["ops-key"] = "the deployment's own"

    with pytest.raises(ValueError, match="'ops-key' is an api key's id"):
        await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="ops-key", key_user_id="owner-key")
    assert pg.policy_body("ops-key")["policy_data"][KEY_FINGERPRINT_CLAIM] == "fp-1"
    assert provider.identities == {"ops-key": "the deployment's own"}
    assert pg.principal("ops-key") is None


async def test_setup_whose_login_is_refused_as_the_bumps_go_down_answers_400_and_leaves_no_owner(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    failing_bumps: _FailingBumps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _RefusingAsTheStoreGoesDown(_RaisingLoginAttaching):
        async def attach_login(self, user_id: str, *, credential: LoginCredential) -> LoginAttachment:
            failing_bumps.left = sys.maxsize
            return await super().attach_login(user_id, credential=credential)

    refusing = _RefusingAsTheStoreGoesDown(LoginAttachError("password must be at least 8 characters"))
    monkeypatch.setattr(setup_ops, "active_login_attaching_provider", lambda: refusing)
    with pytest.raises(BadRequestError, match="password must be at least"):
        await setup_deployment(
            setup_token=SETUP_TOKEN,
            owner_user_id="owner",
            owner_display_name="Owner",
            key_user_id="owner-key",
            login=PasswordCredential(email="owner@example.com", password="short"),
        )
    assert pg.principal("owner") is None
    assert pg.policy("owner") is None

    failing_bumps.left = 0
    attaching = _FakeLoginAttaching(LoginAttachment(attached=True))
    monkeypatch.setattr(setup_ops, "active_login_attaching_provider", lambda: attaching)
    result = await setup_deployment(
        setup_token=SETUP_TOKEN,
        owner_user_id="owner",
        owner_display_name="Owner",
        key_user_id="owner-key",
        login=PasswordCredential(email="owner@example.com", password="s3cret-enough"),
    )
    assert result["api_key"] == "sk-owner-key"
    assert result["login_attached"] is True


@pytest.mark.parametrize("failing", ["setup_lock_key", "setup_throttle_fail_prefix"])
async def test_setup_whose_gate_cannot_be_cleaned_up_returns_the_key_and_warns(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    setup_redis: FakeAsyncRedis,
    operator_token: None,
    role_spy,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    refused = getattr(access_control_settings(), failing)
    delete = setup_redis.delete

    async def delete_unless_refused(*keys: str) -> int:
        if any(key.startswith(refused) for key in keys):
            raise ConnectionError("redis down")
        return await delete(*keys)

    monkeypatch.setattr(setup_redis, "delete", delete_unless_refused)
    result = await setup_deployment(
        setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner", key_user_id="owner-key"
    )
    assert result["api_key"] == "sk-owner-key"
    assert pg.principal("owner") is not None
    (warned,) = [record for record in caplog.records if record.name == setup_gate_mod.logger.name]
    assert warned.levelno == logging.WARNING
    assert "it ends at its lifetime" in warned.getMessage()


async def test_setup_lock_is_mutually_exclusive(setup_redis: FakeAsyncRedis) -> None:
    async with setup_gate_mod.setup_lock():
        with pytest.raises(setup_gate_mod.SetupContendedError):
            async with setup_gate_mod.setup_lock():
                pass  # pragma: no cover - the acquire raises before the body
    async with setup_gate_mod.setup_lock():
        pass


async def test_contended_setup_is_refused_without_initializing(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, setup_redis: FakeAsyncRedis, operator_token: None, role_spy
) -> None:
    async with setup_gate_mod.setup_lock():
        with pytest.raises(ConflictError, match="Already initialized"):
            await setup_deployment(setup_token=SETUP_TOKEN, owner_user_id="owner", owner_display_name="Owner")
    assert provider.identities == {}
    assert pg.principal("owner") is None
