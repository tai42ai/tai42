"""Unit coverage for the small pieces: the ``AuthAdapter`` composition + error
handler, settings pattern compilation + cached accessor, ``TaiUser``, and the
api-key / context-var utilities.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastmcp.server.auth import AccessToken
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from tai42_contract.access_control import acting_principal
from tai42_contract.access_control.context import (
    get_current_user_id,
    reset_request_user_id,
    set_request_user_id,
)
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.template import TemplatedText
from tai42_identity_redis.redis_api_key_provider import RedisApiKeyProvider
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_skeleton.access_control.adapter import AuthAdapter, handle_auth_error
from tai42_skeleton.access_control.backend import (
    AccessControlAuthBackend,
    AuthorizationError,
    CredentialCheckUnavailableError,
    IdentityProviderUnavailableError,
)
from tai42_skeleton.access_control.challenge import McpChallengeMiddleware
from tai42_skeleton.access_control.settings import (
    AccessControlSettings,
    access_control_settings,
)
from tai42_skeleton.access_control.user import TaiUser, is_admin_policy, request_identity, restricted_identity
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL, CallerIdentity

from .._audit_lines import AUDIT_REJECT_LINE, only_audit_line
from .._identity_provider import install_sole_identity_provider
from .._process_app import record_active_auth_provider

# -- AuthAdapter -------------------------------------------------------------


class _StubProvider(IdentityProvider):
    async def validate_token(self, token: str) -> AuthIdentity | None:
        return AuthIdentity(user_id="stub-user", claims={"src": "stub"})


@pytest.fixture(autouse=True)
def _bound_to_the_serving_app(active_auth_providers: dict[str, IdentityProvider]) -> Iterator[None]:
    """The adapter resolves the CURRENT epoch's recorded providers through
    ``tai42_app.accounts``, so bind the forwarding handle to the serving app for each test."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app.instance import app

    with tai42_app.bound(app):
        yield


def test_adapter_builds_middleware_stack_without_resolving_provider():
    # Deferred resolution: constructing the adapter must NOT bind concrete providers
    # (build_app runs before start() populates the registry). The provider list is
    # bound lazily on the first verify_token, so it is None at construction.
    adapter = AuthAdapter(AccessControlSettings())
    assert adapter._internal_verifier._providers is None
    stack = adapter.get_middleware()
    # The MCP challenge, the policy-version scope, authentication, the auth context, the resource guard.
    assert len(stack) == 5
    assert all(isinstance(m, Middleware) for m in stack)
    assert stack[0].cls is McpChallengeMiddleware


def test_adapter_get_identity_providers_resolves_redis_from_active_providers():
    # The adapter resolves the epoch's recorded provider instance (the epoch build's
    # ``probe`` instantiates and records it), not a per-request registry rebuild.
    settings = AccessControlSettings()
    record_active_auth_provider("redis", RedisApiKeyProvider(settings))
    adapter = AuthAdapter(settings)
    providers = adapter._get_identity_providers()
    assert len(providers) == 1
    assert isinstance(providers[0], RedisApiKeyProvider)


def test_adapter_resolves_every_configured_provider_in_order():
    # A two-provider chain resolves both names in configured order.
    settings = AccessControlSettings(auth_providers=["first-stub", "second-stub"])
    record_active_auth_provider("first-stub", _StubProvider())
    record_active_auth_provider("second-stub", _StubProvider())
    adapter = AuthAdapter(settings)
    providers = adapter._get_identity_providers()
    assert len(providers) == 2
    assert all(isinstance(p, _StubProvider) for p in providers)


def test_adapter_returns_empty_stack_when_disabled():
    adapter = AuthAdapter(AccessControlSettings(enable=False))
    assert adapter.get_middleware() == []


def test_adapter_construction_does_not_crash_for_unregistered_provider():
    # THE TIMING TRAP: a provider not yet in the registry (the manifest plugin has
    # not been imported) must NOT crash at construction — build_app runs before
    # start() registers it. Construction stays quiet; resolution is deferred.
    adapter = AuthAdapter(AccessControlSettings(auth_providers=["not-registered-yet"]))
    assert adapter._internal_verifier._providers is None


async def test_adapter_resolves_provider_lazily_after_registration():
    # THE TIMING TRAP, closed: build the adapter BEFORE the epoch records the provider
    # (no crash), then record it (as the epoch build's ``probe`` would), then the first
    # verify_token resolves through the lazily-selected recorded provider.
    settings = AccessControlSettings(auth_providers=["lazy-stub"])
    adapter = AuthAdapter(settings)
    record_active_auth_provider("lazy-stub", _StubProvider())
    token = await adapter.verify_token("raw")
    assert token is not None
    assert token.client_id == "stub-user"
    assert token.claims == {"src": "stub"}
    # The provider list is now bound (memoized) on the verifier.
    bound_providers = adapter._internal_verifier._providers
    assert bound_providers is not None
    assert isinstance(bound_providers[0], _StubProvider)


async def test_adapter_unknown_provider_raises_loudly_on_first_verify():
    # An unknown provider name is a fail-closed LOUD raise on first use, NOT a boot
    # crash (construction succeeded above) and NOT a silent allow. It surfaces as the
    # precise ``IdentityProviderUnavailableError`` (the registry-miss class the backend
    # gate-checks), never a bare KeyError.
    adapter = AuthAdapter(AccessControlSettings(auth_providers=["never-registered"]))
    with pytest.raises(IdentityProviderUnavailableError, match="never-registered"):
        await adapter.verify_token("raw")


async def test_unknown_provider_denies_via_backend_fail_closed():
    # The loud raise from an unknown provider surfaces as a fail-closed DENY through
    # the backend's per-candidate catch: credentials were provided, verification
    # errored, so every candidate is exhausted and the caller is denied — never a
    # silent allow, never a leaked 500.
    settings = AccessControlSettings(auth_providers=["never-registered"])
    adapter = AuthAdapter(settings)
    backend = AccessControlAuthBackend(adapter._internal_verifier, settings)
    conn = HTTPConnection({"type": "http", "headers": [(b"x-api-key", b"some-key")]})
    with pytest.raises(CredentialCheckUnavailableError):
        await backend._get_access_token(conn)


async def test_provider_resolved_once_and_memoized():
    # The verifier binds the provider list on the FIRST verify_token and memoizes it,
    # so every later verify_token reuses the SAME recorded instance rather than
    # re-resolving it from the epoch.
    settings = AccessControlSettings(auth_providers=["memo-stub"])
    recorded = _StubProvider()
    record_active_auth_provider("memo-stub", recorded)
    adapter = AuthAdapter(settings)
    await adapter.verify_token("a")
    await adapter.verify_token("b")
    bound = adapter._internal_verifier._providers
    assert bound is not None
    assert bound[0] is recorded


async def test_adapter_verify_token_delegates_to_internal_verifier(monkeypatch):
    adapter = AuthAdapter(AccessControlSettings())
    sentinel = AccessToken(token="t", client_id="u", scopes=[], claims={})
    received: dict[str, str] = {}

    async def fake_verify(token):
        received["token"] = token
        return sentinel

    monkeypatch.setattr(adapter._internal_verifier, "verify_token", fake_verify)
    assert await adapter.verify_token("anything") is sentinel
    # The token argument is passed straight through to the internal verifier.
    assert received["token"] == "anything"


def _conn() -> HTTPConnection:
    return HTTPConnection({"type": "http", "method": "GET", "path": "/api/things/42", "headers": []})


def test_handle_auth_error_returns_generic_401_and_hides_detail(caplog):
    with caplog.at_level("ERROR"):
        response = handle_auth_error(_conn(), RuntimeError("redis://secret-host:6379 down"))
    assert isinstance(response, JSONResponse)
    assert response.status_code == 401
    # The internal detail must never reach the client body.
    assert b"secret-host" not in response.body
    assert response.body == b'{"error":"Unauthorized"}'
    # But it is logged server-side for operators.
    assert "secret-host" in caplog.text


def test_handle_auth_error_renders_authorization_error_as_generic_403():
    response = handle_auth_error(_conn(), AuthorizationError("Access Denied", principal="alice"))
    assert isinstance(response, JSONResponse)
    assert response.status_code == 403
    assert response.body == b'{"error":"Forbidden"}'


def test_a_refused_signed_in_caller_is_named_on_the_audit_line(caplog):
    with caplog.at_level("INFO"):
        handle_auth_error(_conn(), AuthorizationError("Access Denied", principal="alice"))
    assert only_audit_line(caplog, AUDIT_REJECT_LINE).group("principal") == "alice"


def test_a_refused_target_with_a_dot_segment_is_audited_as_no_route(caplog):
    # The folded form names a route the request was never sent to.
    conn = HTTPConnection({"type": "http", "method": "GET", "path": "/api/tools/../login/methods", "headers": []})
    with caplog.at_level("INFO"):
        handle_auth_error(conn, AuthorizationError("Access Denied", principal="alice"))
    assert only_audit_line(caplog, AUDIT_REJECT_LINE).group("route") == "<unmatched>"


def test_a_credential_check_a_provider_failed_is_answered_503_and_hides_detail(caplog):
    with caplog.at_level("INFO"):
        response = handle_auth_error(_conn(), CredentialCheckUnavailableError("redis://secret-host:6379 down"))
    assert response.status_code == 503
    assert response.body == b'{"error":"Service Unavailable"}'
    line = only_audit_line(caplog, AUDIT_REJECT_LINE)
    assert (line.group("principal"), line.group("status")) == ("unauthenticated", "503")


# -- settings ----------------------------------------------------------------


def test_settings_compile_path_patterns():
    settings = AccessControlSettings(path_patterns={r"^/a/\d+$": "/a/{id}"})
    assert len(settings.compiled_patterns) == 1
    pattern, template = settings.compiled_patterns[0]
    assert pattern.match("/a/5")
    assert template == "/a/{id}"


@pytest.mark.parametrize(
    ("template", "canonical"),
    [("/a/{id}/", "/a/{id}"), ("//a/{id}", "/a/{id}"), ("/a/./{id}", "/a/{id}"), ("/a%20b/{id}", "/a b/{id}")],
)
def test_settings_refuse_a_non_canonical_path_patterns_template(template: str, canonical: str):
    # A template is looked up by exact url in the canonical route table, so a template no
    # row can hold is refused at load, naming the form to supply.
    with pytest.raises(ValueError, match="is not canonical") as exc:
        AccessControlSettings(path_patterns={r"^/a/\d+$": template})
    assert (
        f"path_patterns template {template!r} is not canonical (it canonicalizes to {canonical!r}) "
        "— supply the canonical form"
    ) in str(exc.value)


def test_settings_refuse_a_malformed_path_patterns_template():
    with pytest.raises(ValueError, match=r"path_patterns template '/a%00/\{id\}' is malformed: "):
        AccessControlSettings(path_patterns={r"^/a/\d+$": "/a%00/{id}"})


def test_settings_refuse_a_path_patterns_key_that_is_no_regex():
    with pytest.raises(ValueError, match=r"path_patterns key '\(' is not a valid regex: "):
        AccessControlSettings(path_patterns={"(": "/a/{id}"})


def test_access_control_settings_accessor_returns_settings():
    assert isinstance(access_control_settings(), AccessControlSettings)


def test_auth_providers_default_is_derived_not_hardcoded():
    # Unset, the raw field is None (the platform hard-codes no implementation name) and the
    # chain is DERIVED from the registered identity providers — the autouse fixture registers
    # one, so a deployment that installs any provider boots without naming it.
    assert AccessControlSettings().auth_providers is None
    assert AccessControlSettings().resolved_auth_providers() == ["redis"]


def test_settings_carry_no_route_knowledge_by_default():
    # The login doors and the studio-asset door declare their own reach on their routes, so
    # the operator-surface prefix and pattern lists default empty.
    settings = AccessControlSettings()
    assert settings.always_public_path_prefixes == ()
    assert settings.always_public_route_patterns == ()


def test_auth_providers_derives_from_any_registered_provider(monkeypatch):
    # A NEUTRAL (non-redis) identity provider boots under the derived chain with NO env and
    # NO hardcoded default — the agnostic proof that another provider can use the contract.
    install_sole_identity_provider(_StubProvider(), "neutral-idp")
    assert AccessControlSettings().resolved_auth_providers() == ["neutral-idp"]


def test_auth_providers_parses_json_list_from_env(monkeypatch):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["accounts-postgres", "redis"]')
    reset_all_settings()
    try:
        assert AccessControlSettings().auth_providers == ["accounts-postgres", "redis"]
        assert AccessControlSettings().resolved_auth_providers() == ["accounts-postgres", "redis"]
    finally:
        reset_all_settings()


def test_explicit_empty_auth_providers_with_enable_raises():
    with pytest.raises(ValueError, match="auth_providers is explicitly empty"):
        AccessControlSettings(enable=True, auth_providers=[])


def test_empty_auth_providers_allowed_when_disabled():
    # With the gate off there is no provider to resolve, so an empty list is fine.
    assert AccessControlSettings(enable=False, auth_providers=[]).auth_providers == []


def test_reserved_and_always_public_prefixes_must_be_disjoint():
    with pytest.raises(ValueError, match="overlaps reserved prefix"):
        AccessControlSettings(
            reserved_public_pin_prefixes=("/api/auth",),
            always_public_path_prefixes=("/api/auth/login",),
        )


@pytest.mark.parametrize(
    ("prefix", "refusal"),
    [
        ("/api/auth/", r"reserved_public_pin_prefixes entry '/api/auth/' is not canonical"),
        ("/api//auth", r"reserved_public_pin_prefixes entry '/api//auth' is not canonical"),
        ("api/auth", r"reserved_public_pin_prefixes entry 'api/auth' must be an absolute path"),
        ("/api/a%2Fb", r"reserved_public_pin_prefixes entry '/api/a%2Fb' carries a percent-encoded byte"),
    ],
)
def test_a_reserved_prefix_no_request_could_match_is_refused(prefix: str, refusal: str):
    with pytest.raises(ValueError, match=refusal):
        AccessControlSettings(reserved_public_pin_prefixes=(prefix,))


def test_disjoint_prefixes_are_accepted():
    settings = AccessControlSettings(
        reserved_public_pin_prefixes=("/api/auth",),
        always_public_path_prefixes=("/api/login",),
    )
    assert settings.always_public_path_prefixes == ("/api/login",)


# -- claim-link settings -----------------------------------------------------


def test_claim_link_settings_defaults():
    settings = AccessControlSettings()
    assert settings.claim_prefix == "ac:claim:"
    assert settings.claim_link_ttl_seconds == 600
    assert settings.claim_link_max_ttl_seconds == 3600


def test_claim_link_ttl_above_ceiling_raises():
    with pytest.raises(ValueError, match="claim_link_ttl_seconds"):
        AccessControlSettings(claim_link_ttl_seconds=7200, claim_link_max_ttl_seconds=3600)


def test_claim_link_ttl_non_positive_raises():
    with pytest.raises(ValueError, match="claim_link_ttl_seconds"):
        AccessControlSettings(claim_link_ttl_seconds=0)


def test_claim_link_ttl_at_ceiling_is_accepted():
    settings = AccessControlSettings(claim_link_ttl_seconds=3600, claim_link_max_ttl_seconds=3600)
    assert settings.claim_link_ttl_seconds == 3600


# -- is_admin_policy discriminator -------------------------------------------


def test_is_admin_policy_true_for_condition_free_wildcard():
    # A top-level condition-free ["*"] principal (no owner) is admin.
    assert is_admin_policy(AccessPolicy(scopes=["*"]), None) is True


def test_is_admin_policy_false_for_conditioned_wildcard():
    assert (
        is_admin_policy(AccessPolicy(scopes=["*"], condition=TemplatedText(content='.request.method == "GET"')), None)
        is False
    )
    assert is_admin_policy(AccessPolicy(scopes=["*"], condition=TemplatedText(id="tmpl")), None) is False


def test_is_admin_policy_owned_key_of_admin_owner_is_admin():
    # The owner's own key: a condition-free ["*"] key under a condition-free ["*"] owner is
    # admin because the owner is.
    admin_owner = AccessPolicy(scopes=["*"])
    assert is_admin_policy(AccessPolicy(scopes=["*"]), admin_owner) is True


def test_is_admin_policy_owned_key_of_conditioned_owner_is_not_admin():
    # A condition-free ["*"] key owned by a CONDITIONED (editor) owner inherits the owner's
    # jq base through the owner-condition conjunct — NOT admin (the you-plus escalation).
    editor_owner = AccessPolicy(scopes=["*"], condition=TemplatedText(content='.request.method == "GET"'))
    assert is_admin_policy(AccessPolicy(scopes=["*"]), editor_owner) is False


def test_is_admin_policy_owned_key_attenuated_below_wildcard_is_not_admin():
    # A scoped owner attenuates a ["*"] key below full scopes, so the EFFECTIVE scopes are
    # not ["*"] and it is not admin.
    scoped_owner = AccessPolicy(scopes=["read"])
    assert is_admin_policy(AccessPolicy(scopes=["*"]), scoped_owner) is False


def test_is_admin_policy_false_for_scoped_policy():
    assert is_admin_policy(AccessPolicy(scopes=["read"]), None) is False


# -- TaiUser -----------------------------------------------------------------


def test_tai_user_exposes_identity():
    user = TaiUser(AccessToken(token="t", client_id="u42", scopes=[], claims={}))
    assert user.is_authenticated is True
    assert user.display_name == "u42"
    assert user.identity == "u42"


# -- restricted_identity / request_identity seam -----------------------------


def _identity(
    user_id: str | None, principal: str | None, *, is_admin: bool = False, principal_is_admin: bool = False
) -> CallerIdentity:
    return CallerIdentity(
        user_id=user_id,
        principal=principal,
        is_admin=is_admin,
        principal_is_admin=principal_is_admin,
        key_fingerprint="fp",
    )


def test_acting_principal_is_the_bound_identitys_principal_never_its_key():
    with execution_identity_scope(_identity("key-1", "owner-9")):
        assert acting_principal() == "owner-9"


def test_acting_principal_never_reads_the_request_scope_caller():
    uid_token = set_request_user_id("key-1")
    try:
        assert acting_principal() is None
    finally:
        reset_request_user_id(uid_token)


def test_restricted_identity_and_request_identity_for_owned_key():
    # A non-administrator's owned key acts as its owner but is confined to its OWN key, not its
    # owner's (each key is its own island): restricted_identity returns the key, and
    # request_identity is (key, key).
    with execution_identity_scope(_identity("key-1", "owner-9")):
        assert restricted_identity() == "key-1"
        assert request_identity() == ("key-1", "key-1")


def test_restricted_identity_none_for_admin_owned_key():
    # An administrator is never restricted: its owned key keeps the full view.
    with execution_identity_scope(_identity("k-admin", "root", is_admin=True, principal_is_admin=True)):
        assert restricted_identity() is None
        assert request_identity() == ("k-admin", None)


def test_restricted_identity_none_for_an_administrator_s_key_narrowed_below_admin():
    # The role is the principal's: a key whose own grants are narrower than its administrator's is never restricted.
    with execution_identity_scope(_identity("k-narrow", "root", principal_is_admin=True)):
        assert restricted_identity() is None
        assert request_identity() == ("k-narrow", None)


@pytest.mark.parametrize("own_id", ["key-2", "alice"], ids=["ownerless-key", "account"])
def test_restricted_identity_none_for_an_identity_acting_as_itself(own_id: str):
    # An ownerless key or an account acts as itself: nothing to confine it to but its own view.
    with execution_identity_scope(_identity(own_id, own_id)):
        assert restricted_identity() is None
        assert request_identity() == (own_id, None)


def test_restricted_identity_none_for_the_internal_principal():
    with execution_identity_scope(INTERNAL_PRINCIPAL):
        assert restricted_identity() is None
        assert request_identity() == (None, None)


def test_restricted_identity_and_request_identity_when_no_identity_bound():
    assert restricted_identity() is None
    assert request_identity() == (None, None)


# -- utils -------------------------------------------------------------------


def test_hash_api_key_is_deterministic_sha256():
    digest = hash_api_key("sk-abc")
    assert digest == hash_api_key("sk-abc")
    assert len(digest) == 64
    assert digest != hash_api_key("sk-xyz")


def test_user_id_context_set_get_reset():
    assert get_current_user_id() is None
    token = set_request_user_id("u-ctx")
    assert get_current_user_id() == "u-ctx"
    reset_request_user_id(token)
    assert get_current_user_id() is None
