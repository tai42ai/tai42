"""The create of a custom connector: each refusal is made before anything is written, and on a real Postgres and Redis
the record lands with its client and its listing or not at all.

An integration test needs a live backend: set ``TAI42_SKELETON_REAL_PG=1``, point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres and ``CONNECTOR_STORE_REDIS_URL`` at a Redis. Selected without them, it fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr, ValidationError
from tai42_contract.connectors import types as contract_types
from tai42_contract.connectors.types import NoCredential, OAuthCredential
from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.connectors.command_server.server_save import ListedServer, SaveStepFailedError
from tai42_skeleton.connectors.custom import create, save
from tai42_skeleton.connectors.custom.create import ConnectorCreate, create_connector
from tai42_skeleton.connectors.custom.store import ConnectorNameTakenError, read_custom_connector
from tai42_skeleton.connectors.store.client_store import ConnectorClientStore
from tai42_skeleton.connectors.store.listing_store import read_connector_listings
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotSupportedError
from tai42_skeleton.sandbox_profiles import pointer

from ..._fakes.ownership_check import set_ownership_gate
from ._saves import (
    LISTED_BY_SAVE,
    SEVERAL_ACCOUNTS,
    SaveRun,
    connectors_named,
    discovered,
    listed_tools,
    reach_connectors,
    real_save_run,
)

URL = "https://mcp.acme.test/mcp"
ISSUER = "https://id.acme.test"
FORM = {"kind": "form", "fields": [{"name": "X-Key", "label": "Key"}]}


def by_url(**fields: Any) -> ConnectorCreate:
    """A connector by URL with no credential, ``fields`` over it."""
    body = {
        "name": "relay",
        "display_name": "Relay",
        "type": "mcp-url",
        "definition": {"url": URL},
        "credential": {"kind": "none"},
    }
    return ConnectorCreate.model_validate({**body, **fields})


def listed_by_save(**fields: Any) -> ConnectorCreate:
    return by_url(**{"type": LISTED_BY_SAVE.id, "definition": {"source": "one"}, **fields})


@pytest.fixture
def remounted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Each connector the workers were told of, with whether its record stood by then."""
    told: list[tuple[str, bool]] = []

    async def remount(connector_id: str) -> None:
        told.append((connector_id, await read_custom_connector(connector_id) is not None))

    monkeypatch.setattr(create, "remount_on_every_worker", remount)
    return told


@pytest.fixture(autouse=True)
def _asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name is free, a command server is offered, and the deployment's own principal acts."""
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setitem(contract_types._CONNECTOR_TYPES, LISTED_BY_SAVE.id, LISTED_BY_SAVE)
    monkeypatch.setattr(create, "require_connector_store", lambda: None)
    monkeypatch.setattr(save, "command_server_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(save, "refuse_taken_name", AsyncMock())
    monkeypatch.setattr(pointer, "resolve_sandbox_profile", AsyncMock())


@pytest.fixture
def nothing_written(monkeypatch: pytest.MonkeyPatch) -> None:
    def opened() -> None:
        raise AssertionError("a transaction was opened")

    monkeypatch.setattr(create, "record_transaction", opened)


# -- refusals, nothing written ----------------------------------------------------------------------


@pytest.mark.usefixtures("nothing_written")
@pytest.mark.parametrize(
    ("given", "text"),
    [
        (by_url(name="Relay"), "connector name Relay must match ^[a-z][a-z0-9_]{0,31}$"),
        (by_url(name="re__lay"), "connector name re__lay must not hold __ or end in _"),
        (by_url(name="relay_"), "connector name relay_ must not hold __ or end in _"),
        (by_url(definition={}), "url is required"),
        (by_url(definition={"url": URL, "port": "1"}), "port is not a field of type mcp-url"),
        (by_url(sandbox_profile="lab"), "sandbox_profile is not a field of type mcp-url"),
        (by_url(runs_as="key-1"), "runs_as is not a field of type mcp-url"),
        (by_url(session_ttl_seconds=0), "invalid connector: session_ttl_seconds"),
        (by_url(type="telnet"), "type telnet is not a registered type"),
        (by_url(category="nowhere"), "category nowhere is not one of"),
        (listed_by_save(credential=FORM), "credential kind form is not one of test-listed's kinds: none"),
        (by_url(credential={"kind": "form", "fields": [{"name": "a b", "label": "Key"}]}), "field name a b must match"),
    ],
)
async def test_a_declaration_its_type_refuses_is_not_created(given: ConnectorCreate, text: str) -> None:
    with pytest.raises(BadRequestError) as caught:
        await create_connector(given)
    assert text in caught.value.message


@pytest.mark.parametrize(
    "credential", [{"kind": "none", "client": {"client_id": "own"}}, {**FORM, "client": {"client_id": "own"}}]
)
def test_a_client_is_given_with_a_sign_in_alone(credential: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="client is given with an oauth credential alone"):
        by_url(credential=credential)


def test_the_client_s_secret_is_not_shown() -> None:
    given = by_url(credential={"kind": "oauth", "client": {"client_id": "own", "client_secret": "s3cret"}})
    assert "s3cret" not in repr(given)


@pytest.mark.usefixtures("nothing_written")
async def test_a_taken_name_is_refused_with_its_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    taken = AsyncMock(side_effect=ConflictError("relay is taken by preset relay"))
    monkeypatch.setattr(save, "refuse_taken_name", taken)
    with pytest.raises(ConflictError, match="relay is taken by preset relay"):
        await create_connector(by_url())


@pytest.mark.usefixtures("nothing_written")
async def test_a_command_server_is_refused_where_none_is_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(save, "command_server_refusal", AsyncMock(return_value="The deployment runs no sandbox."))
    with pytest.raises(BadRequestError, match=r"^The deployment runs no sandbox\.$"):
        await create_connector(listed_by_save())


async def test_with_no_connector_store_the_create_is_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused() -> None:
        raise NotSupportedError("not configured")

    monkeypatch.setattr(create, "require_connector_store", refused)
    with pytest.raises(NotSupportedError):
        await create_connector(by_url())


@pytest.mark.usefixtures("nothing_written")
@pytest.mark.parametrize(
    ("raised", "text"),
    [
        (HeldNameGoneError("gone"), "sandbox_profile lab is not yours or does not exist"),
        (RecordDisabledError(SANDBOX_PROFILE_KIND, "lab"), "sandbox profile lab is disabled"),
    ],
)
async def test_a_sandbox_profile_out_of_the_maker_s_use_is_refused(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, text: str
) -> None:
    monkeypatch.setattr(pointer, "resolve_sandbox_profile", AsyncMock(side_effect=raised))
    with pytest.raises(BadRequestError) as caught:
        await create_connector(listed_by_save(sandbox_profile="lab"))
    assert (caught.value.message, caught.value.extra) == (text, {"field": "sandbox_profile"})


@pytest.mark.usefixtures("nothing_written")
@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("accounts", "connector mail is not yours or does not exist"),
        ("values", "variable mail is not yours or does not exist"),
    ],
)
async def test_a_name_the_definition_holds_out_of_the_maker_s_reach_is_refused(
    monkeypatch: pytest.MonkeyPatch, field: str, text: str
) -> None:
    monkeypatch.setattr(save, "connectors_in_reach", AsyncMock(return_value={}))
    monkeypatch.setattr(save, "read_variables", AsyncMock(return_value={}))
    with pytest.raises(BadRequestError) as caught:
        await create_connector(listed_by_save(definition={"source": "one", field: ["mail"]}))
    assert caught.value.message == text


@pytest.mark.usefixtures("nothing_written")
async def test_a_connector_of_several_accounts_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    reach_connectors(monkeypatch, mail="one", chat="many")
    started = AsyncMock(side_effect=SaveStepFailedError("exit code 1"))
    monkeypatch.setattr(save, "prepare_and_list", started)
    with pytest.raises(BadRequestError) as caught:
        await create_connector(listed_by_save(definition={"source": "one", "accounts": ["mail", "chat"]}))
    assert caught.value.message == SEVERAL_ACCOUNTS
    started.assert_not_awaited()


@pytest.mark.usefixtures("nothing_written")
async def test_a_server_that_does_not_start_is_not_created(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_MCP_CALL_TIMEOUT_SECONDS", "40")
    monkeypatch.setenv("TAI_MCP_MCP_PROBE_TIMEOUT", "7")
    reset_all_settings()
    started = AsyncMock(side_effect=SaveStepFailedError("exit code 1"))
    monkeypatch.setattr(save, "prepare_and_list", started)
    with pytest.raises(BadRequestError) as caught:
        await create_connector(listed_by_save())
    assert caught.value.message == "Relay did not start: exit code 1"
    assert started.await_args is not None
    [server] = started.await_args.args
    assert (server.call_timeout_seconds, server.probe_timeout_seconds) == (40.0, 7.0)


# -- the sign-in ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("challenge", "scopes"), [(("mail.read",), ["mail.read"]), (None, ["read"])], ids=["challenged", "published"]
)
async def test_the_sign_in_is_kept_as_discovered(
    monkeypatch: pytest.MonkeyPatch, challenge: tuple[str, ...] | None, scopes: list[str]
) -> None:
    found = discovered(ISSUER, URL, challenge_scopes=challenge, client_id_document_supported=True)
    monkeypatch.setattr(save, "discover_or_refuse", AsyncMock(return_value=found))
    client = save.GivenClient(client_id="own", client_secret=SecretStr("s3cret"))
    credential, kept = await save.declared_credential(save.GivenOAuth(client=client), URL)
    assert credential == OAuthCredential(
        issuer=ISSUER, resource=URL, scopes=scopes, registration_published=True, client_document_accepted=True
    )
    assert kept is not None
    assert (kept.issuer, kept.client_id, kept.auth_method) == (ISSUER, "own", "client_secret_post")


async def test_a_client_that_does_not_fit_its_secret_is_refused_naming_the_client_s_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(save, "discover_or_refuse", AsyncMock(return_value=discovered(ISSUER, URL)))
    client = save.GivenClient(client_id="own", token_endpoint_auth_method="client_secret_post")
    with pytest.raises(BadRequestError) as caught:
        await save.declared_credential(save.GivenOAuth(client=client), URL)
    assert caught.value.message == "client_secret_post needs a client secret"
    assert caught.value.extra == {"field": "client_secret"}


async def test_no_sign_in_is_discovered_where_none_is_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = AsyncMock()
    monkeypatch.setattr(save, "discover_or_refuse", asked)
    assert await save.declared_credential(NoCredential(), None) == (NoCredential(), None)
    asked.assert_not_awaited()


# -- the write --------------------------------------------------------------------------------------


@pytest.fixture
async def run(process_app_bound: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SaveRun]:
    async with real_save_run(monkeypatch, "one transaction over the tables a create fills") as run:
        yield run


@pytest.mark.integration
async def test_the_record_and_its_client_are_stored_and_every_worker_is_told(
    run: SaveRun, remounted: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(save, "discover_or_refuse", AsyncMock(return_value=discovered(ISSUER, URL)))
    name = run.name()
    credential = {"kind": "oauth", "client": {"client_id": "own", "client_secret": "s3cret"}}
    created = await create_connector(
        by_url(name=name, credential=credential, session_ttl_seconds=3600, **{"with": "*"})
    )

    assert await read_custom_connector(created.connector_id) == created
    assert created.connector_id.startswith(f"{name}_")
    assert created.session_ttl_seconds == 3600
    assert (created.owner, created.visibility, created.shared_with) == (DEPLOYMENT_PRINCIPAL, "shared", "*")
    client = await ConnectorClientStore().manual(created.connector_id)
    assert client is not None
    assert (client.issuer, client.client_id) == (ISSUER, "own")
    assert remounted == [(created.connector_id, True)]


@pytest.mark.integration
async def test_a_server_listed_by_its_save_is_stored_with_what_the_save_found(
    run: SaveRun, remounted: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = ListedServer(prepared={"lock.txt": "1"}, tools=listed_tools("send", "read"))
    monkeypatch.setattr(save, "prepare_and_list", AsyncMock(return_value=listed))
    created = await create_connector(listed_by_save(name=run.name()))

    assert created.prepared == {"lock.txt": "1"}
    [kept] = await read_connector_listings(created.connector_id)
    assert (kept.title, [tool.name for tool in kept.tools]) == (created.connector_id, ["send", "read"])


@pytest.mark.integration
async def test_a_create_whose_client_is_not_stored_stores_nothing(
    run: SaveRun, remounted: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(save, "discover_or_refuse", AsyncMock(return_value=discovered(ISSUER, URL)))
    lost = SimpleNamespace(put_manual=AsyncMock(side_effect=ConnectionError("the database went away")))
    monkeypatch.setattr(save.client_store, "active_client_store", lambda: lost)
    name = run.name()
    with pytest.raises(ConnectionError):
        await create_connector(by_url(name=name, credential={"kind": "oauth", "client": {"client_id": "own"}}))
    assert await connectors_named(name) == 0
    assert remounted == []


@pytest.mark.integration
async def test_of_two_creates_of_one_name_one_stands(run: SaveRun, remounted: list[tuple[str, bool]]) -> None:
    name = run.name()
    outcomes = await asyncio.gather(*(create_connector(by_url(name=name)) for _ in range(2)), return_exceptions=True)
    [refused] = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert isinstance(refused, ConnectorNameTakenError)
    assert str(refused) == f"{name} is taken by connector {name}"
    assert await connectors_named(name) == 1


@pytest.mark.integration
async def test_a_create_whose_caller_stops_waiting_is_finished(
    run: SaveRun, remounted: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    started, go_on = asyncio.Event(), asyncio.Event()

    async def listing(_server: object) -> ListedServer:
        started.set()
        await park_until(go_on)
        return ListedServer(prepared={}, tools=listed_tools("send"))

    monkeypatch.setattr(save, "prepare_and_list", listing)
    name = run.name()
    creating = asyncio.create_task(create_connector(listed_by_save(name=name)))
    await wait_reached(started, "the server's start")
    creating.cancel()
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await creating
    assert await connectors_named(name) == 1
    assert len(remounted) == 1
