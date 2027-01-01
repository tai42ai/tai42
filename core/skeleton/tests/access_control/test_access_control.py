"""Conformance + behavior tests for the access_control feature.

Conformance asserts the local implementations satisfy the
``tai42_contract.access_control`` protocols/ABCs they are meant to implement.
Behavior exercises the policy enforcer's jq evaluation on simple cases (no redis).
"""

import pytest
from starlette.authentication import AuthenticationError
from tai42_contract.access_control.identity import (
    AuthIdentity,
)
from tai42_contract.access_control.identity import (
    IdentityProvider as ContractIdentityProvider,
)
from tai42_contract.access_control.verifier import Verifier as ContractVerifier

from tai42_skeleton.access_control.policy import PolicyEnforcer, RenderedCondition
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.verifier import AccessControlVerifier


class _StubProvider(ContractIdentityProvider):
    async def validate_token(self, token: str):
        return AuthIdentity(user_id="u", claims={})


def _settings() -> AccessControlSettings:
    return AccessControlSettings()


def test_verifier_satisfies_contract_protocol():
    verifier = AccessControlVerifier(_settings(), providers=[_StubProvider()])
    assert isinstance(verifier, ContractVerifier)


async def test_enforce_empty_expression_is_noop():
    assert await PolicyEnforcer(_settings()).enforce({"anything": 1}, RenderedCondition("", configured=False)) is None


@pytest.mark.usefixtures("empty_jq_library")
async def test_enforce_passes_when_condition_true():
    assert (
        await PolicyEnforcer(_settings()).enforce(
            {"scopes": ["admin"]}, RenderedCondition('.scopes | index("admin") != null', configured=True)
        )
        is None
    )


@pytest.mark.usefixtures("empty_jq_library")
async def test_enforce_raises_on_violation():
    enforcer = PolicyEnforcer(_settings())
    # ``match`` pins the generic message: a regression that re-wraps this as
    # "Policy error: ..." (leaking internals) would fail this assertion.
    with pytest.raises(AuthenticationError, match="Policy violation"):
        await enforcer.enforce({"plan": "free"}, RenderedCondition('.plan == "pro"', configured=True))


@pytest.mark.parametrize(
    ("context", "expression"),
    [
        ({"scopes": ["admin"]}, ".scopes"),  # truthy list, not literal ``true``
        ({"n": 5}, ".n"),  # truthy number
        ({"s": "yes"}, ".s"),  # truthy string
    ],
)
@pytest.mark.usefixtures("empty_jq_library")
async def test_enforce_denies_truthy_non_true_results(context, expression):
    # The jq result must be literally ``true`` to allow. A truthy-but-not-``true``
    # value (a list, a number, a string) must DENY. This guards against a future
    # loosening to ``if not result`` (Python-truthiness), which would flip these
    # deny cases into allow.
    enforcer = PolicyEnforcer(_settings())
    with pytest.raises(AuthenticationError, match="Policy violation"):
        await enforcer.enforce(context, RenderedCondition(expression, configured=True))


async def test_enforce_denies_configured_condition_that_renders_empty():
    # A condition WAS configured but rendered to an empty string (a false jinja
    # branch, an undefined var). This must DENY (fail closed), not be mistaken for
    # "no condition configured" (which would fail open and allow the caller).
    enforcer = PolicyEnforcer(_settings())
    with pytest.raises(AuthenticationError, match="Policy violation"):
        await enforcer.enforce({"anything": 1}, RenderedCondition("", configured=True))


async def test_enforce_allows_when_no_condition_configured():
    # Genuinely no condition configured -> nothing to enforce -> allow.
    enforcer = PolicyEnforcer(_settings())
    assert await enforcer.enforce({"anything": 1}, RenderedCondition("", configured=False)) is None


def test_settings_compose_redis_connection_not_inherit():
    settings = _settings()
    # The redis connection is a composed field, not mixed into the feature config.
    assert not hasattr(settings, "client_kwargs")
    # No hidden localhost default: an unconfigured auth gate carries a None URL,
    # so an enabled-but-unconfigured deployment fails loudly at the boot probe rather
    # than silently probing localhost. The resilience knobs still ride the connection.
    assert settings.redis.client_kwargs()["url"] is None
    assert settings.redis.socket_timeout == 5
    assert settings.redis.retry_on_timeout is True


def test_redis_url_uses_access_control_prefix(monkeypatch):
    # The auth-gate redis is configured by ACCESS_CONTROL_REDIS_URL (its own
    # prefix, matching the interactions/hooks/connector-store siblings).
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("ACCESS_CONTROL_REDIS_URL", "redis://ac-host:6390/2")
    assert AccessControlSettings().redis.redis_url == "redis://ac-host:6390/2"


def test_bare_redis_url_does_not_configure_access_control(monkeypatch):
    # Regression guard: the auth gate must NOT silently read the shared REDIS_URL
    # (it has its own ACCESS_CONTROL_ prefix). With no ACCESS_CONTROL_REDIS_URL and no
    # TAI_DEFAULT_REDIS_URL, the gate is unconfigured — a None URL, never a
    # hidden localhost default nor the bare REDIS_URL.
    monkeypatch.delenv("ACCESS_CONTROL_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://should-not-apply:1/9")
    assert AccessControlSettings().redis.redis_url is None


# -- SPA-shell settings validation (supplement + acknowledged allowlist) ------


def test_spa_settings_defaults_are_canonical_and_valid():
    # The shipped defaults validate: the derived supplement + acknowledged operational
    # routes are absolute, canonical, and disjoint from the always-public surface.
    s = AccessControlSettings()
    assert s.spa_shell_public is True
    assert s.reserved_operational_supplement == ("/openapi.json",)
    # The operational probes plus the public-by-declaration routes — the webhook ingress
    # door, the trigger-link door, the OAuth client-identity document, the MCP
    # protected-resource metadata documents, the authorization-server metadata document
    # and the SPA shell catch-all — acknowledged by their REGISTERED (template) strings.
    assert s.acknowledged_public_routes == (
        "/health",
        "/ready",
        "/universal_webhook/{topic}",
        "/trigger/{token}",
        "/oauth/client-metadata.json",
        "/.well-known/oauth-protected-resource/{endpoint_path:path}",
        "/.well-known/oauth-authorization-server",
        "/{spa_path:path}",
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reserved_operational_supplement", ("openapi.json",)),  # not absolute
        ("reserved_operational_supplement", ("/a/../b",)),  # non-canonical (dot segments)
        ("reserved_operational_supplement", ("/a//b",)),  # non-canonical (double slash)
        ("reserved_operational_supplement", ("/a%2Fb",)),  # non-canonical (encoded byte)
        ("reserved_operational_supplement", ("/portal/x",)),  # overlaps always-public
        ("acknowledged_public_routes", ("/portal",)),  # overlaps always-public
        ("acknowledged_public_routes", ("relative",)),  # not absolute
    ],
)
def test_spa_settings_reject_invalid_entries(field, value):
    # An entry under a control-plane prefix is refused by the boot audit, which reads the
    # served control-plane prefixes (``tests/access_control/test_startup.py``).
    with pytest.raises(ValueError, match=r"entry|absolute|canonical|overlaps"):
        AccessControlSettings(always_public_path_prefixes=("/portal",), **{field: value})
