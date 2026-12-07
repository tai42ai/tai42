"""The marketplace's connector doors against a loopback protocol fixture and the in-memory client store: the
look-up of an address (persisting nothing), and the vendor app of an installed item's connector — its set,
read, removal and discovery, the issuer it is stored for, its refusals, and the secret kept out of every answer
and every log record."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.operations import connector_vendor_app as vendor_ops
from tai42_skeleton.operations import marketplace_address as address_ops

from ..client_store_fake import FakeClientStore
from ..conftest import ACME_ISSUER, form_way, make_discovered_descriptor, make_form_stdio_descriptor
from ..oauth_fakes import FakeOAuthServer, Reply
from .conftest import install_in_place

ORIGIN = "https://app.example.com"
CALLBACK = "https://app.example.com/oauth-bridge.html"
SECRET = "s3cr3t-client-value"


pytestmark = pytest.mark.usefixtures("allow_loopback", "fresh_discovery_cache")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTORS_REDIRECT_URI_ALLOWLIST", ORIGIN)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    reset_all_settings()


@pytest.fixture
def taken(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The names an address look-up counts as taken (the installed connectors', the stores' rows)."""
    names: set[str] = set()

    async def _taken(manifest_dict: Any) -> set[str]:
        return set(names)

    class _Config:
        def read_manifest_document(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(address_ops.address_items, "taken_names", _taken)
    monkeypatch.setattr(address_ops.ConfigService, "from_app", classmethod(lambda cls: _Config()))
    return names


def _publish(
    fake: FakeOAuthServer,
    servers: tuple[str, ...] = ("/a",),
    *,
    registration: tuple[str, ...] = (),
    resource_name: str | None = None,
    scopes: list[str] | None = None,
    **metadata,
) -> str:
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    document: dict = {"resource": mcp, "authorization_servers": [f"{fake.base}{p}" for p in servers]}
    if resource_name is not None:
        document["resource_name"] = resource_name
    if scopes is not None:
        document["scopes_supported"] = scopes
    fake.json("/prm", document)
    for path in servers:
        extra = dict(metadata)
        if path in registration:
            extra["registration_endpoint"] = f"{fake.base}{path}/register"
        fake.authorization_server(path, **extra)
    return mcp


def _remote(fake: FakeOAuthServer, servers: tuple[str, ...] = ("/a",), **metadata) -> None:
    """Install the discovered connector ``remote`` (item ``remote``) on the server publishing ``servers``."""
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake, servers, **metadata)))


# -- every operation refuses with the store off --------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda: address_ops.marketplace_discover(address="https://mcp.example.com/mcp", origin=ORIGIN),
        lambda: vendor_ops.put_vendor_app(item="acme", connector="acme", client_id="app"),
        lambda: vendor_ops.get_vendor_app(item="acme", connector="acme"),
        lambda: vendor_ops.delete_vendor_app(item="acme", connector="acme"),
        lambda: vendor_ops.discover_vendor_app(item="acme", connector="acme"),
    ],
)
async def test_every_operation_refuses_with_the_store_off(monkeypatch: pytest.MonkeyPatch, call) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    reset_all_settings()
    with pytest.raises(NotSupportedError) as info:
        await call()
    assert info.value.extra["code"] == "connectors-not-configured"


# -- the look-up of an address -------------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://mcp.example.com/mcp", "https://u:p@mcp.example.com/mcp", "https://x.test/m#f"])
async def test_an_address_that_is_not_https_is_refused_before_any_request(taken, fake: FakeOAuthServer, url) -> None:
    with pytest.raises(BadRequestError):
        await address_ops.marketplace_discover(address=url, origin=ORIGIN)
    assert fake.received == []


async def test_a_look_up_returns_the_facts_and_persists_nothing(
    harness, taken, fake: FakeOAuthServer, client_store_fake: FakeClientStore
) -> None:
    rows_before = list(client_store_fake.rows)
    mcp = _publish(fake, servers=("/b", "/a"), registration=("/b",), resource_name="Team tools", scopes=["files"])
    view = await address_ops.marketplace_discover(address=mcp, origin=ORIGIN)
    assert view["url"] == mcp
    assert view["resource"] == mcp
    assert view["resource_name"] == "Team tools"
    assert view["issuer"] == f"{fake.base}/b"
    assert view["authorization_servers"] == [f"{fake.base}/b", f"{fake.base}/a"]
    assert view["registration_supported"] is True
    assert view["automatic_client"] is True
    assert view["scopes_supported"] == ["files"]
    assert view["suggested_id"] == "mcp_127_0_0_1"
    assert view["suggested_display_name"] == "Team tools"
    assert view["redirect_uri"] == CALLBACK
    assert client_store_fake.rows == rows_before


async def test_a_look_up_suggests_a_name_past_every_taken_one(taken, fake: FakeOAuthServer) -> None:
    taken.update({"mcp_127_0_0_1", "mcp_127_0_0_1_2"})
    view = await address_ops.marketplace_discover(address=_publish(fake), origin=ORIGIN)
    assert view["suggested_id"] == "mcp_127_0_0_1_3"
    assert view["suggested_display_name"] == "127.0.0.1"


async def _address_install_spec(fake: FakeOAuthServer, **fields: Any) -> Any:
    given = {"name": None, "display_name": None, "description": None, "icon_url": None, "category": None}
    return await address_ops.address_install_spec(_publish(fake), scopes=None, **{**given, **fields})


async def test_an_install_spec_that_breaks_the_plugin_spec_names_its_fields_never_the_dump(
    taken, fake: FakeOAuthServer
) -> None:
    with pytest.raises(BadRequestError) as info:
        await _address_install_spec(fake, name="Bad Name")
    text = str(info.value)
    assert text.startswith("invalid address install spec: name: ")
    assert "; provides.0.name: " in text
    assert "; provides.0.connector.id: " in text
    assert "input_value=" not in text
    assert "errors.pydantic.dev" not in text


async def test_an_install_spec_with_an_unseeded_category_names_the_seeded_ones(taken, fake: FakeOAuthServer) -> None:
    with pytest.raises(BadRequestError, match=r"^category nope is not one of "):
        await _address_install_spec(fake, category="nope")


async def test_a_server_without_registration_needs_client_credentials(taken, fake: FakeOAuthServer) -> None:
    view = await address_ops.marketplace_discover(address=_publish(fake), origin=ORIGIN)
    assert view["registration_supported"] is False
    assert view["automatic_client"] is False


async def test_an_origin_off_the_allow_list_gives_no_redirect_uri(taken, fake: FakeOAuthServer) -> None:
    view = await address_ops.marketplace_discover(address=_publish(fake), origin="https://elsewhere.example.com")
    assert view["redirect_uri"] is None


@pytest.mark.parametrize(
    ("setup", "step_text"),
    [("no-metadata", "publishes no OAuth metadata"), ("mismatch", "names a different resource")],
)
async def test_a_failed_look_up_is_a_400_naming_the_step(taken, fake: FakeOAuthServer, setup, step_text) -> None:
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    if setup == "mismatch":
        fake.json("/prm", {"resource": "https://other.example.com/mcp", "authorization_servers": [f"{fake.base}/a"]})
    with pytest.raises(BadRequestError, match=step_text) as info:
        await address_ops.marketplace_discover(address=mcp, origin=ORIGIN)
    assert info.value.extra["step"] in ("resource-metadata", "resource-mismatch")


async def test_a_private_address_refused_by_the_guard_names_the_allowance(
    taken, fake: FakeOAuthServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TAI_URL_GUARD_ALLOW_CIDRS")
    reset_all_settings()
    with pytest.raises(BadRequestError, match="TAI_URL_GUARD_ALLOW_CIDRS") as info:
        await address_ops.marketplace_discover(address=_publish(fake), origin=ORIGIN)
    assert info.value.extra["step"] == "url-refused"
    assert fake.received == []


# -- the vendor app: which connector ---------------------------------------------------------------


async def test_an_item_that_ships_no_such_connector_is_a_404(harness) -> None:
    with pytest.raises(NotFoundError, match="no installed item other ships connector acme"):
        await vendor_ops.get_vendor_app(item="other", connector="acme")
    with pytest.raises(NotFoundError, match="no installed item acme ships connector nope"):
        await vendor_ops.put_vendor_app(item="acme", connector="nope", client_id="app")


async def test_a_connector_with_no_oauth_way_is_a_400(harness) -> None:
    for call in (
        vendor_ops.get_vendor_app(item="widgets", connector="widgets"),
        vendor_ops.put_vendor_app(item="widgets", connector="widgets", client_id="app"),
        vendor_ops.delete_vendor_app(item="widgets", connector="widgets"),
        vendor_ops.discover_vendor_app(item="widgets", connector="widgets"),
    ):
        with pytest.raises(BadRequestError, match="connector widgets takes no vendor app: none of its ways is oauth"):
            await call


async def test_a_connector_with_no_vendor_app_answers_a_404(harness, client_store_fake: FakeClientStore) -> None:
    await client_store_fake.delete_manual("acme")
    with pytest.raises(NotFoundError, match="connector acme of acme has no vendor app"):
        await vendor_ops.get_vendor_app(item="acme", connector="acme")


# -- the vendor app of a declared sign-in --------------------------------------------------------


async def test_set_read_and_remove_the_vendor_app_of_a_declared_sign_in(
    harness, client_store_fake: FakeClientStore, caplog
) -> None:
    with caplog.at_level(logging.DEBUG):
        view = await vendor_ops.put_vendor_app(item="acme", connector="acme", client_id="app-2", client_secret=SECRET)
    expected = {
        "client_id": "app-2",
        "token_endpoint_auth_method": "client_secret_post",
        "issuer": ACME_ISSUER,
        "secret_set": True,
    }
    assert view == expected
    assert await vendor_ops.get_vendor_app(item="acme", connector="acme") == expected
    assert SECRET not in caplog.text
    removed = await vendor_ops.delete_vendor_app(item="acme", connector="acme")
    assert removed == expected
    assert await client_store_fake.manual("acme") is None


async def test_a_declared_sign_in_takes_only_its_own_issuer(harness) -> None:
    with pytest.raises(BadRequestError, match="does not list the sign-in service") as info:
        await vendor_ops.put_vendor_app(item="acme", connector="acme", client_id="app", issuer="https://other.test")
    assert info.value.extra["issuers"] == [ACME_ISSUER]


async def test_the_discovery_of_a_declared_sign_in_answers_its_one_issuer_with_no_call(harness) -> None:
    view = await vendor_ops.discover_vendor_app(item="acme", connector="acme", origin=ORIGIN)
    assert view == {"authorization_servers": [ACME_ISSUER], "redirect_uri": CALLBACK, "client_set": True}


# -- the vendor app of a discovered sign-in --------------------------------------------------------


async def test_set_with_no_issuer_and_no_stored_one_is_refused_naming_the_listed_ones(
    harness, fake: FakeOAuthServer
) -> None:
    _remote(fake, servers=("/b", "/a"))
    with pytest.raises(BadRequestError) as info:
        await vendor_ops.put_vendor_app(item="remote", connector="remote", client_id="app", client_secret=SECRET)
    assert info.value.extra["code"] == "connector-client-issuer-required"
    assert info.value.extra["issuers"] == [f"{fake.base}/b", f"{fake.base}/a"]


async def test_set_stores_the_vendor_app_for_the_chosen_issuer_and_keeps_it_on_a_changed_secret(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
) -> None:
    _remote(fake, servers=("/b", "/a"))
    issuer = f"{fake.base}/a"
    await vendor_ops.put_vendor_app(
        item="remote", connector="remote", client_id="app", client_secret=SECRET, issuer=issuer
    )
    view = await vendor_ops.put_vendor_app(item="remote", connector="remote", client_id="app", client_secret="new")
    assert view["issuer"] == issuer
    stored = await client_store_fake.manual("remote")
    assert stored is not None
    assert (stored.issuer, stored.client_secret) == (issuer, "new")


async def test_set_refuses_an_issuer_the_server_does_not_list(harness, fake: FakeOAuthServer) -> None:
    _remote(fake)
    with pytest.raises(BadRequestError, match="does not list the sign-in service"):
        await vendor_ops.put_vendor_app(item="remote", connector="remote", client_id="app", issuer=f"{fake.base}/c")


@pytest.mark.parametrize(
    ("advertised", "secret", "requested", "expected"),
    [
        (None, SECRET, None, "client_secret_post"),
        (["client_secret_basic"], SECRET, None, "client_secret_basic"),
        (None, None, None, "none"),
        (None, SECRET, "client_secret_basic", "client_secret_basic"),
    ],
)
async def test_the_authentication_method(harness, fake: FakeOAuthServer, advertised, secret, requested, expected):
    metadata = {} if advertised is None else {"token_endpoint_auth_methods_supported": advertised}
    _remote(fake, **metadata)
    view = await vendor_ops.put_vendor_app(
        item="remote",
        connector="remote",
        client_id="app",
        client_secret=secret,
        token_endpoint_auth_method=requested,
        issuer=f"{fake.base}/a",
    )
    assert view["token_endpoint_auth_method"] == expected
    assert view["secret_set"] is (secret is not None)


@pytest.mark.parametrize(
    ("advertised", "secret", "requested"),
    [
        (["client_secret_post"], SECRET, "client_secret_basic"),
        (None, SECRET, "none"),
        (None, None, "client_secret_post"),
    ],
)
async def test_a_method_the_server_does_not_list_or_that_does_not_fit_the_secret_is_refused(
    harness, fake: FakeOAuthServer, advertised, secret, requested
):
    metadata = {} if advertised is None else {"token_endpoint_auth_methods_supported": advertised}
    _remote(fake, **metadata)
    with pytest.raises(BadRequestError):
        await vendor_ops.put_vendor_app(
            item="remote",
            connector="remote",
            client_id="app",
            client_secret=secret,
            token_endpoint_auth_method=requested,
            issuer=f"{fake.base}/a",
        )


async def test_the_discovery_of_a_discovered_sign_in_lists_its_servers(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
) -> None:
    _remote(fake, servers=("/b", "/a"), registration=("/b",))
    view = await vendor_ops.discover_vendor_app(item="remote", connector="remote", origin=ORIGIN)
    assert view == {
        "authorization_servers": [f"{fake.base}/b", f"{fake.base}/a"],
        "redirect_uri": CALLBACK,
        "client_set": True,
    }
    assert [row for row in client_store_fake.rows if row.connector_id == "remote"] == []


async def test_the_discovery_says_no_client_is_set_until_a_vendor_app_is(harness, fake: FakeOAuthServer) -> None:
    _remote(fake)
    assert (await vendor_ops.discover_vendor_app(item="remote", connector="remote"))["client_set"] is False
    await vendor_ops.put_vendor_app(item="remote", connector="remote", client_id="app", issuer=f"{fake.base}/a")
    assert (await vendor_ops.discover_vendor_app(item="remote", connector="remote"))["client_set"] is True


async def test_a_discovery_failure_during_set_is_a_400(harness, fake: FakeOAuthServer) -> None:
    install_in_place(make_discovered_descriptor(mcp_url=f"{fake.base}/mcp"))
    fake.protected_mcp("/mcp", pointer=None)
    fake.route("GET", "/never", Reply(status=404))
    with pytest.raises(BadRequestError):
        await vendor_ops.put_vendor_app(item="remote", connector="remote", client_id="app", issuer=f"{fake.base}/a")


async def test_every_connector_with_an_oauth_way_takes_a_vendor_app(harness, client_store_fake) -> None:
    """One store for every OAuth connector, whatever its other ways: a form way beside it changes nothing."""
    descriptor = make_form_stdio_descriptor()
    oauth = harness[5]["acme"].ways[0]
    scoped = {sid: sub.model_copy(update={"scopes": ["s"]}) for sid, sub in descriptor.sub_services.items()}
    ways = [form_way(descriptor.ways[0].credential.fields), oauth]
    install_in_place(descriptor.model_copy(update={"ways": ways, "sub_services": scoped}))
    with pytest.raises(BadRequestError):
        # A declared sign-in's issuer must be the one it names.
        await vendor_ops.put_vendor_app(item="widgets", connector="widgets", client_id="app", issuer="https://x.test")
    view = await vendor_ops.put_vendor_app(item="widgets", connector="widgets", client_id="app")
    assert view["issuer"] == ACME_ISSUER
