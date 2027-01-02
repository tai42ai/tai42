"""A connector's vendor-app operations against a loopback protocol fixture and the in-memory client store: the
vendor app — its set, read, removal and discovery, the issuer it is stored
for, its refusals, and the secret kept out of every answer and every log record."""

from __future__ import annotations

import base64
import logging
import socket

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.operations import connector_vendor_app as vendor_ops
from tai42_skeleton.operations.connector_discovery import discover_or_refuse, probe_or_refuse
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError

from ..client_store_fake import FakeClientStore
from ..conftest import ACME_ISSUER, form_way, make_discovered_descriptor, make_form_stdio_descriptor
from ..custom._records import custom_record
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


def _publish(
    fake: FakeOAuthServer,
    servers: tuple[str, ...] = ("/a",),
    *,
    registration: tuple[str, ...] = (),
    **metadata,
) -> str:
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    document: dict = {"resource": mcp, "authorization_servers": [f"{fake.base}{p}" for p in servers]}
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
        lambda: vendor_ops.put_vendor_app(connector_id="acme", client_id="app"),
        lambda: vendor_ops.get_vendor_app(connector_id="acme"),
        lambda: vendor_ops.delete_vendor_app(connector_id="acme"),
        lambda: vendor_ops.discover_vendor_app(connector_id="acme"),
    ],
)
async def test_every_operation_refuses_with_the_store_off(monkeypatch: pytest.MonkeyPatch, call) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    reset_all_settings()
    with pytest.raises(NotSupportedError) as info:
        await call()
    assert info.value.extra["code"] == "connectors-not-configured"
    assert info.value.message.startswith("the connector store is not configured")


# -- the discovery's refusals --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "step", "step_text"),
    [
        (
            "no-metadata",
            "resource-metadata",
            "/mcp publishes no sign-in: connect it with fields or with no credential$",
        ),
        ("mismatch", "resource-mismatch", "names a different resource"),
    ],
)
async def test_a_failed_discovery_is_a_400_naming_the_step(
    harness, fake: FakeOAuthServer, setup, step, step_text
) -> None:
    mcp = f"{fake.base}/mcp"
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    if setup == "mismatch":
        fake.json("/prm", {"resource": "https://other.example.com/mcp", "authorization_servers": [f"{fake.base}/a"]})
    with pytest.raises(BadRequestError, match=step_text) as info:
        await vendor_ops.discover_vendor_app(connector_id="remote")
    assert info.value.extra == {"code": "connector-discovery-failed", "step": step}


async def test_a_private_address_refused_by_the_guard_names_the_allowance(
    harness, fake: FakeOAuthServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote(fake)
    monkeypatch.delenv("TAI_URL_GUARD_ALLOW_CIDRS")
    reset_all_settings()
    with pytest.raises(BadRequestError, match="TAI_URL_GUARD_ALLOW_CIDRS") as info:
        await vendor_ops.discover_vendor_app(connector_id="remote")
    assert info.value.extra["step"] == "url-refused"
    assert fake.received == []


# -- the probe of a server by its address -----------------------------------------------------------


async def test_a_probed_server_s_sign_in_is_discovered_with_no_second_request_to_it(fake: FakeOAuthServer) -> None:
    mcp = _publish(fake)
    probe = await probe_or_refuse(mcp)
    found = await discover_or_refuse(mcp, resource=probe.resource)
    assert found.issuer == f"{fake.base}/a"
    assert [r.path for r in fake.received] == ["/mcp", "/prm", "/.well-known/oauth-authorization-server/a"]


async def test_a_probe_of_a_server_that_does_not_answer_is_a_400_saying_so(fake: FakeOAuthServer) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    with pytest.raises(BadRequestError, match=f"^{url} did not answer: ") as info:
        await probe_or_refuse(url)
    assert info.value.extra["step"] == "challenge"


# -- the vendor app: which connector ---------------------------------------------------------------


async def test_a_connector_that_does_not_exist_is_a_404(harness) -> None:
    for call in (
        vendor_ops.get_vendor_app(connector_id="nope"),
        vendor_ops.put_vendor_app(connector_id="nope", client_id="app"),
        vendor_ops.delete_vendor_app(connector_id="nope"),
        vendor_ops.discover_vendor_app(connector_id="nope"),
    ):
        with pytest.raises(NotFoundError, match=r"^connector nope is not yours or does not exist$"):
            await call


async def test_a_connector_with_no_oauth_way_is_a_400(harness) -> None:
    for call in (
        vendor_ops.get_vendor_app(connector_id="widgets"),
        vendor_ops.put_vendor_app(connector_id="widgets", client_id="app"),
        vendor_ops.delete_vendor_app(connector_id="widgets"),
        vendor_ops.discover_vendor_app(connector_id="widgets"),
    ):
        with pytest.raises(BadRequestError, match=r"^connector widgets has no oauth way$"):
            await call


async def test_a_custom_connector_s_client_is_its_maker_s_alone(harness, client_store_fake: FakeClientStore) -> None:
    custom = custom_connector_entry(custom_record())
    registry.hold_custom_connectors([custom])
    connector_id = custom.descriptor.id
    for call in (
        vendor_ops.get_vendor_app(connector_id=connector_id),
        vendor_ops.put_vendor_app(connector_id=connector_id, client_id="app"),
        vendor_ops.delete_vendor_app(connector_id=connector_id),
        vendor_ops.discover_vendor_app(connector_id=connector_id),
    ):
        with pytest.raises(BadRequestError, match=r"^the client of a custom connector is its maker's: edit the"):
            await call


async def test_a_connector_with_no_vendor_app_answers_a_404(harness, client_store_fake: FakeClientStore) -> None:
    await client_store_fake.delete_manual("acme")
    with pytest.raises(NotFoundError, match=r"^connector acme has no vendor app$"):
        await vendor_ops.get_vendor_app(connector_id="acme")


# -- the vendor app of a declared sign-in --------------------------------------------------------


async def test_set_read_and_remove_the_vendor_app_of_a_declared_sign_in(
    harness, client_store_fake: FakeClientStore, caplog
) -> None:
    with caplog.at_level(logging.DEBUG):
        view = await vendor_ops.put_vendor_app(connector_id="acme", client_id="app-2", client_secret=SECRET)
    expected = {
        "client_id": "app-2",
        "token_endpoint_auth_method": "client_secret_post",
        "issuer": ACME_ISSUER,
        "secret_set": True,
    }
    assert view == expected
    assert await vendor_ops.get_vendor_app(connector_id="acme") == expected
    assert SECRET not in caplog.text
    removed = await vendor_ops.delete_vendor_app(connector_id="acme")
    assert removed == expected
    assert await client_store_fake.manual("acme") is None


async def test_an_app_saved_with_an_empty_secret_has_none(harness, client_store_fake: FakeClientStore) -> None:
    view = await vendor_ops.put_vendor_app(connector_id="acme", client_id="app-2", client_secret="")
    assert (view["secret_set"], view["token_endpoint_auth_method"]) == (False, "none")
    stored = await client_store_fake.manual("acme")
    assert stored is not None
    assert stored.client_secret is None


async def test_a_vendor_app_no_key_opens_is_removed_and_answers_what_stands_outside_its_seal(
    harness, client_store_fake: FakeClientStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await vendor_ops.put_vendor_app(connector_id="acme", client_id="app-2", client_secret=SECRET)
    monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(bytes(range(64, 96))).decode())
    reset_all_settings()
    removed = await vendor_ops.delete_vendor_app(connector_id="acme")
    assert removed == {
        "client_id": "app-2",
        "issuer": ACME_ISSUER,
        "token_endpoint_auth_method": None,
        "secret_set": None,
    }
    assert client_store_fake.rows == []


async def test_removing_a_vendor_app_that_is_not_there_is_a_404(harness, client_store_fake: FakeClientStore) -> None:
    client_store_fake.rows.clear()
    with pytest.raises(NotFoundError, match=r"^connector acme has no vendor app$"):
        await vendor_ops.delete_vendor_app(connector_id="acme")


@pytest.mark.parametrize("key", [None, "not-base64!"], ids=["missing", "malformed"])
async def test_a_vendor_app_saved_without_a_usable_key_names_the_setting(
    harness, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    if key is None:
        monkeypatch.delenv("CONNECTORS_KEK")
    else:
        monkeypatch.setenv("CONNECTORS_KEK", key)
    reset_all_settings()
    with pytest.raises(NotSupportedError, match="CONNECTORS_KEK") as info:
        await vendor_ops.put_vendor_app(connector_id="acme", client_id="app", client_secret=SECRET)
    assert info.value.extra["code"] == "connectors-kek-misconfigured"


async def test_a_declared_sign_in_takes_only_its_own_issuer(harness) -> None:
    with pytest.raises(BadRequestError, match="does not list the sign-in service") as info:
        await vendor_ops.put_vendor_app(connector_id="acme", client_id="app", issuer="https://other.test")
    assert info.value.extra["issuers"] == [ACME_ISSUER]


async def test_the_discovery_of_a_declared_sign_in_answers_its_one_issuer_with_no_call(harness) -> None:
    view = await vendor_ops.discover_vendor_app(connector_id="acme")
    assert view == {
        "authorization_servers": [ACME_ISSUER],
        "redirect_uris": [CALLBACK],
        "client_set": True,
        "automatic_client": "none",
    }


# -- the vendor app of a discovered sign-in --------------------------------------------------------


async def test_set_with_no_issuer_and_no_stored_one_is_refused_naming_the_listed_ones(
    harness, fake: FakeOAuthServer
) -> None:
    _remote(fake, servers=("/b", "/a"))
    with pytest.raises(BadRequestError) as info:
        await vendor_ops.put_vendor_app(connector_id="remote", client_id="app", client_secret=SECRET)
    assert info.value.extra["code"] == "connector-client-issuer-required"
    assert info.value.extra["issuers"] == [f"{fake.base}/b", f"{fake.base}/a"]


async def test_set_stores_the_vendor_app_for_the_chosen_issuer_and_keeps_it_on_a_changed_secret(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
) -> None:
    _remote(fake, servers=("/b", "/a"))
    issuer = f"{fake.base}/a"
    await vendor_ops.put_vendor_app(connector_id="remote", client_id="app", client_secret=SECRET, issuer=issuer)
    view = await vendor_ops.put_vendor_app(connector_id="remote", client_id="app", client_secret="new")
    assert view["issuer"] == issuer
    stored = await client_store_fake.manual("remote")
    assert stored is not None
    assert (stored.issuer, stored.client_secret) == (issuer, "new")


async def test_set_refuses_an_issuer_the_server_does_not_list(harness, fake: FakeOAuthServer) -> None:
    _remote(fake)
    with pytest.raises(BadRequestError, match="does not list the sign-in service"):
        await vendor_ops.put_vendor_app(connector_id="remote", client_id="app", issuer=f"{fake.base}/c")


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
        connector_id="remote",
        client_id="app",
        client_secret=secret,
        token_endpoint_auth_method=requested,
        issuer=f"{fake.base}/a",
    )
    assert view["token_endpoint_auth_method"] == expected
    assert view["secret_set"] is (secret is not None)


@pytest.mark.parametrize(
    ("advertised", "secret", "requested", "field"),
    [
        (["client_secret_post"], SECRET, "client_secret_basic", "token_endpoint_auth_method"),
        (["none"], SECRET, None, "token_endpoint_auth_method"),
        (None, SECRET, "none", "client_secret"),
        (None, None, "client_secret_post", "client_secret"),
    ],
)
async def test_a_method_the_server_does_not_list_or_that_does_not_fit_the_secret_is_refused_naming_its_member(
    harness, fake: FakeOAuthServer, advertised, secret, requested, field
):
    metadata = {} if advertised is None else {"token_endpoint_auth_methods_supported": advertised}
    _remote(fake, **metadata)
    with pytest.raises(BadRequestError) as info:
        await vendor_ops.put_vendor_app(
            connector_id="remote",
            client_id="app",
            client_secret=secret,
            token_endpoint_auth_method=requested,
            issuer=f"{fake.base}/a",
        )
    assert info.value.extra == {"field": field}


async def test_the_discovery_of_a_discovered_sign_in_lists_its_servers(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
) -> None:
    _remote(fake, servers=("/b", "/a"), registration=("/b",))
    view = await vendor_ops.discover_vendor_app(connector_id="remote")
    assert view == {
        "authorization_servers": [f"{fake.base}/b", f"{fake.base}/a"],
        "redirect_uris": [CALLBACK],
        "client_set": False,
        "automatic_client": "dynamic",
    }
    assert [row for row in client_store_fake.rows if row.connector_id == "remote"] == []


async def test_a_working_sign_in_service_listed_behind_a_broken_one_can_be_chosen(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
) -> None:
    _remote(fake, servers=("/b", "/a"), token_endpoint_auth_methods_supported=["client_secret_basic"])
    fake.authorization_server("/b", pkce=[])
    view = await vendor_ops.discover_vendor_app(connector_id="remote")
    assert view["authorization_servers"] == [f"{fake.base}/b", f"{fake.base}/a"]
    assert view["automatic_client"] == "none"
    stored = await vendor_ops.put_vendor_app(
        connector_id="remote", client_id="app", client_secret=SECRET, issuer=f"{fake.base}/a"
    )
    assert (stored["issuer"], stored["token_endpoint_auth_method"]) == (f"{fake.base}/a", "client_secret_basic")
    with pytest.raises(BadRequestError, match="PKCE"):
        await vendor_ops.put_vendor_app(
            connector_id="remote", client_id="app", client_secret=SECRET, issuer=f"{fake.base}/b"
        )


async def test_set_reads_the_server_once_and_only_the_chosen_services_metadata(harness, fake: FakeOAuthServer) -> None:
    _remote(fake, servers=("/b", "/a"))
    await vendor_ops.put_vendor_app(connector_id="remote", client_id="app", issuer=f"{fake.base}/a")
    assert [r.path for r in fake.received] == ["/mcp", "/prm", "/.well-known/oauth-authorization-server/a"]


async def test_the_discovery_says_no_client_is_set_until_a_vendor_app_is(harness, fake: FakeOAuthServer) -> None:
    _remote(fake)
    assert (await vendor_ops.discover_vendor_app(connector_id="remote"))["client_set"] is False
    await vendor_ops.put_vendor_app(connector_id="remote", client_id="app", issuer=f"{fake.base}/a")
    assert (await vendor_ops.discover_vendor_app(connector_id="remote"))["client_set"] is True


async def test_a_discovery_failure_during_set_is_a_400(harness, fake: FakeOAuthServer) -> None:
    install_in_place(make_discovered_descriptor(mcp_url=f"{fake.base}/mcp"))
    fake.protected_mcp("/mcp", pointer=None)
    fake.route("GET", "/never", Reply(status=404))
    with pytest.raises(BadRequestError):
        await vendor_ops.put_vendor_app(connector_id="remote", client_id="app", issuer=f"{fake.base}/a")


async def test_every_connector_with_an_oauth_way_takes_a_vendor_app(harness, client_store_fake) -> None:
    """One store for every OAuth connector, whatever its other ways: a form way beside it changes nothing."""
    descriptor = make_form_stdio_descriptor()
    oauth = harness[4]["acme"].ways[0]
    scoped = {sid: sub.model_copy(update={"scopes": ["s"]}) for sid, sub in descriptor.sub_services.items()}
    ways = [form_way(descriptor.ways[0].credential.fields), oauth]
    install_in_place(descriptor.model_copy(update={"ways": ways, "sub_services": scoped}))
    with pytest.raises(BadRequestError):
        # A declared sign-in's issuer must be the one it names.
        await vendor_ops.put_vendor_app(connector_id="widgets", client_id="app", issuer="https://x.test")
    view = await vendor_ops.put_vendor_app(connector_id="widgets", client_id="app")
    assert view["issuer"] == ACME_ISSUER
