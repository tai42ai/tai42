"""The advertised authorization servers and the declaration check at build.

The door is on only when an active identity provider declares or runs an authorization server AND
``TAI_PUBLIC_BASE_URL`` is set; ``advertised_authorization_servers`` is the one
definition of that switch. A bad declaration fails the build naming the provider; a
declaring provider with no public URL logs one warning.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from tai42_contract.access_control.identity import AuthIdentity, AuthorizationServerMetadata, IdentityProvider
from tai42_contract.app import tai42_app
from tai42_kit.access_control import registry
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control.advertised import (
    advertised_authorization_servers,
    mcp_metadata_url,
    mcp_resource_url,
    own_authorization_server,
)
from tai42_skeleton.access_control.errors import AccessControlStartError
from tai42_skeleton.access_control.startup import probe_identity_provider
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate

from .._deployment_settings import set_public_base_url
from .._fakes.access_control_gate import set_access_control

PUBLIC_URL = "https://mcp.example"


class _DeclaringProvider(IdentityProvider):
    """A neutral provider that declares a fixed list of authorization servers."""

    def __init__(self, servers: tuple[str, ...] = ()) -> None:
        self._servers = servers

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def authorization_servers(self) -> tuple[str, ...]:
        return self._servers


def _metadata(host: str) -> AuthorizationServerMetadata:
    return AuthorizationServerMetadata(
        authorization_endpoint=f"https://{host}/authorize",
        token_endpoint=f"https://{host}/token",
        response_types_supported=["code"],
        grant_types_supported=["authorization_code"],
        code_challenge_methods_supported=["S256"],
        token_endpoint_auth_methods_supported=["none"],
        client_id_metadata_document_supported=True,
    )


class _ServingProvider(_DeclaringProvider):
    """A neutral provider that runs an authorization server itself, and may declare others."""

    def __init__(self, metadata: AuthorizationServerMetadata, servers: tuple[str, ...] = ()) -> None:
        super().__init__(servers)
        self._metadata = metadata

    def authorization_server_metadata(self) -> AuthorizationServerMetadata | None:
        return self._metadata


class _DefaultProvider(IdentityProvider):
    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None


@pytest.fixture(autouse=True)
def _bound_app() -> Iterator[None]:
    with tai42_app.bound(app):
        yield
    reset_all_settings()


def _chain(monkeypatch: pytest.MonkeyPatch, providers: dict[str, IdentityProvider], *, public_url: str | None) -> None:
    """The identity-provider chain ``providers`` under access control on, behind ``public_url``."""
    set_access_control(monkeypatch, enable=True)
    for name, provider in providers.items():
        registry.register_identity_provider(name, lambda _settings, provider=provider: provider)
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", json.dumps(list(providers)))
    set_public_base_url(monkeypatch, public_url)


async def test_the_set_is_ordered_and_de_duplicated_over_two_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _DeclaringProvider(("https://b.example", "https://a.example"))
    second = _DeclaringProvider(("https://a.example", "https://c.example"))
    _chain(monkeypatch, {"first": first, "second": second}, public_url=PUBLIC_URL)
    await probe_identity_provider()
    assert advertised_authorization_servers() == ("https://b.example", "https://a.example", "https://c.example")


async def test_a_provider_with_the_default_contributes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(
        monkeypatch,
        {"plain": _DefaultProvider(), "declaring": _DeclaringProvider(("https://a.example",))},
        public_url=PUBLIC_URL,
    )
    await probe_identity_provider()
    assert advertised_authorization_servers() == ("https://a.example",)


async def test_no_declaring_provider_advertises_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(monkeypatch, {"plain": _DefaultProvider()}, public_url=PUBLIC_URL)
    await probe_identity_provider()
    assert advertised_authorization_servers() == ()


async def test_the_own_address_stands_after_every_declared_server(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(
        monkeypatch,
        {
            "serving": _ServingProvider(_metadata("own.example"), ("https://b.example",)),
            "declaring": _DeclaringProvider(("https://a.example",)),
        },
        public_url=PUBLIC_URL,
    )
    await probe_identity_provider()
    assert advertised_authorization_servers() == ("https://b.example", "https://a.example", PUBLIC_URL)


async def test_the_own_address_a_provider_also_declares_is_listed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(
        monkeypatch,
        {
            "declaring": _DeclaringProvider((PUBLIC_URL, "https://a.example")),
            "serving": _ServingProvider(_metadata("own.example")),
        },
        public_url=PUBLIC_URL,
    )
    await probe_identity_provider()
    assert advertised_authorization_servers() == (PUBLIC_URL, "https://a.example")


async def test_the_own_address_stands_alone_where_none_is_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(
        monkeypatch,
        {"plain": _DefaultProvider(), "serving": _ServingProvider(_metadata("own.example"))},
        public_url="https://MCP.example:443/",
    )
    await probe_identity_provider()
    assert advertised_authorization_servers() == (PUBLIC_URL,)


async def test_a_serving_provider_without_a_public_url_advertises_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(monkeypatch, {"serving": _ServingProvider(_metadata("own.example"))}, public_url=None)
    await probe_identity_provider()
    assert advertised_authorization_servers() == ()
    assert own_authorization_server() is None


async def test_the_own_server_is_the_first_answer_in_the_configured_order(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _metadata("first.example"), _metadata("second.example")
    _chain(
        monkeypatch,
        {"plain": _DefaultProvider(), "z-first": _ServingProvider(first), "a-second": _ServingProvider(second)},
        public_url=PUBLIC_URL,
    )
    await probe_identity_provider()
    assert own_authorization_server() == (PUBLIC_URL, first)


async def test_access_control_off_advertises_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(monkeypatch, {"declaring": _DeclaringProvider(("https://a.example",))}, public_url=PUBLIC_URL)
    await probe_identity_provider()
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    reset_all_settings()
    assert advertised_authorization_servers() == ()


@pytest.mark.parametrize(
    "value",
    [
        "http://issuer.example",
        "https://issuer.example?x=1",
        "https://issuer.example#f",
        "https://user@issuer.example",
        "issuer.example",
        "/relative",
        "",
    ],
)
async def test_an_invalid_declared_value_fails_the_build_naming_the_provider(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _chain(monkeypatch, {"bad-issuer": _DeclaringProvider((value,))}, public_url=PUBLIC_URL)
    with pytest.raises(AccessControlStartError, match="'bad-issuer'") as raised:
        await probe_identity_provider()
    assert "issuer.example" not in str(raised.value)


async def test_a_loopback_http_issuer_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(monkeypatch, {"local": _DeclaringProvider(("http://127.0.0.1:8080/realm",))}, public_url=PUBLIC_URL)
    await probe_identity_provider()
    assert advertised_authorization_servers() == ("http://127.0.0.1:8080/realm",)


async def test_a_declared_server_without_a_public_url_boots_warns_once_and_advertises_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _chain(monkeypatch, {"declaring": _DeclaringProvider(("https://a.example",))}, public_url=None)
    with caplog.at_level("WARNING", logger="tai42_skeleton.access_control.advertised"):
        await probe_identity_provider()
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "'declaring'" in warnings[0].getMessage()
    assert "TAI_PUBLIC_BASE_URL" in warnings[0].getMessage()
    assert advertised_authorization_servers() == ()


async def test_a_provider_missing_outside_a_reload_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _chain(monkeypatch, {"declaring": _DeclaringProvider(("https://a.example",))}, public_url=PUBLIC_URL)
    await probe_identity_provider()
    app._serving_core.active_auth_providers.pop("declaring")
    with pytest.raises(RuntimeError, match="'declaring'"):
        advertised_authorization_servers()
    with pytest.raises(RuntimeError, match="'declaring'"):
        own_authorization_server()


async def test_a_provider_missing_during_a_reload_contributes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    serving = _ServingProvider(_metadata("own.example"), ("https://a.example",))
    _chain(monkeypatch, {"declaring": serving}, public_url=PUBLIC_URL)
    await probe_identity_provider()
    app._serving_core.active_auth_providers.pop("declaring")
    monkeypatch.setattr(type(reload_gate), "reloading", property(lambda _self: True))
    assert advertised_authorization_servers() == ()
    assert own_authorization_server() is None


def test_the_door_urls_are_composed_from_the_public_url_only(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, "https://edge.example/tenant")
    assert mcp_resource_url("/mcp") == "https://edge.example/tenant/mcp"
    assert mcp_metadata_url("/app/svc/sse") == (
        "https://edge.example/tenant/.well-known/oauth-protected-resource/app/svc/sse"
    )
