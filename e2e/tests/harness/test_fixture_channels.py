"""The two fake channel items whose accounts are connections: each module registers its connector's steps and every
route its spec declares, each marked account or key is refused at its step, a send and a door post end where they
should, and the tool item's answer never holds the credential."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    ChannelAddressError,
    ChannelDeliveryError,
    ChannelNotification,
    InboundAnswerOutcome,
)
from tai42_contract.connectors import ConnectionCredential, ConnectionRefusal, ResolvedConnection
from tai42_contract.connectors.call import bound_call_connection
from tai42_contract.connectors.steps import ConnectionSteps, ExternalCredential, StepRefusal
from tai42_contract.interactions import MediaItem, MediaKind
from tai42_kit.conversations.testing import CorrelationStoreRedis, StubChannels, StubConversations
from tai42_skeleton.app.importer import import_or_reload_package
from tai42_skeleton.app.mount_map import bind_module, build_mount_map
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.connectors.connection_steps import connection_steps, registrations_fresh

from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures import probe_record
from tai42_e2e_fixtures.account_channel import (
    DOOR_BODY_BYTES_MAX,
    DOOR_SECRET,
    DOOR_SECRET_HEADER,
    HELD_RECIPIENT_PREFIX,
    address_release_key,
    reads_key,
    receive_post,
    sends_key,
)
from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.line_steps import (
    LINE_CONNECTION_STEPS,
    OUT_OF_USE_EVENT,
    OUT_OF_USE_TEXT,
    PROBE_STANDS,
    PROBE_UNREACHABLE,
    RECIPIENT_REFUSAL,
    REFUSED_RECIPIENT_MARK,
    REFUSED_SEND_MARK,
    SEND_REFUSAL,
    UNREACHABLE_TEXT,
    VERIFY_REFUSAL,
    VERIFY_REFUSED_KEY,
    VERIFY_UNREACHABLE_KEY,
    line_identity,
    probe_answer_key,
    probe_read_key,
    probe_refusal,
    tool_credential_key,
)
from tai42_e2e_fixtures.two_way_steps import (
    ACCOUNT_EXTRA,
    EXCHANGE_REFUSAL,
    EXCHANGE_REFUSED_ACCOUNT,
    KEY_EXTRA,
    TWO_WAY_CONNECTION_STEPS,
    UNKNOWN_KEY_REFUSAL,
    account_key,
    exchange_key,
)
from tai42_e2e_kinds.names import (
    LINE_CHANNEL,
    LINE_CHANNEL_MODULE,
    LINE_CONNECTOR,
    LINE_DEFAULT_CONNECTION_SETTING,
    LINE_DETAIL,
    LINE_FIELD,
    LINE_USER_MODULE,
    LINE_WAY,
    TWO_WAY_CHANNEL,
    TWO_WAY_CHANNEL_CONNECTOR,
    TWO_WAY_CHANNEL_MODULE,
    TWO_WAY_FIELD,
    TWO_WAY_PASTE_WAY,
)

pytestmark = pytest.mark.needs("no-stack")

LINE_KEY = "key-one"
LINE = line_identity(LINE_KEY)
CONNECTION = ResolvedConnection(
    id="connection-one",
    connector_id=LINE_CONNECTOR,
    connector_display_name="Line",
    way=LINE_WAY,
    kind="form",
    owner="alice",
    shared=True,
    account_identity=LINE,
    details={LINE_DETAIL: "Line one"},
    enabled_sub_services=[],
    single=None,
    created_at=datetime(2026, 1, 1, tzinfo=UTC),
    credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
    credential=ConnectionCredential(fields={LINE_FIELD: SecretStr(LINE_KEY)}),
)


class ProbeStore(CorrelationStoreRedis):
    """The probe store in memory: the correlation commands and the record lists."""

    def __init__(self) -> None:
        super().__init__()
        self.lists: dict[str, list[str]] = {}

    async def rpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        return self.lists.get(key, [])

    def records(self, key: str) -> list[dict[str, Any]]:
        return [json.loads(raw) for raw in self.lists.get(f"e2e:rec:{key}", [])]


class Connections:
    """The ``connectors`` facet over the one line's connection; ``answer`` is what it resolves to."""

    def __init__(self) -> None:
        self.answer: ResolvedConnection | ConnectionRefusal = CONNECTION
        self.errors: list[tuple[str, str]] = []

    async def resolve_by_account(
        self, connector_id: str, account: str
    ) -> ResolvedConnection | ConnectionRefusal | None:
        return self.answer if (connector_id, account) == (LINE_CONNECTOR, LINE) else None

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        return self.answer if connection_id == CONNECTION.id else None

    async def write_error(self, connection_id: str, text: str) -> None:
        self.errors.append((connection_id, text))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> ProbeStore:
    held = ProbeStore()

    @asynccontextmanager
    async def ctx(*_: object):
        yield held

    monkeypatch.setattr(probe_record, "client_ctx", ctx)
    return held


@pytest.fixture
def app(store: ProbeStore) -> Iterator[SimpleNamespace]:
    stub = SimpleNamespace(
        channels=StubChannels(), conversations=StubConversations(accept_options=()), connectors=Connections()
    )
    with tai42_app.bound(stub):  # type: ignore[arg-type]
        yield stub


async def _loaded(module: str) -> tuple[ModuleType, Any]:
    """The item's module, imported under its mount on the bound app, and the mount."""

    async def no_overrides() -> dict[str, dict[str, str]]:
        return {}

    mount = (await build_mount_map([module], [], no_overrides))[module]
    with bind_module(mount):
        import_or_reload_package(module)
    return sys.modules[module], mount


async def _verified(steps: ConnectionSteps, way: str, field: str, value: str) -> str | None:
    """The account ``steps`` read under ``value``."""
    assert steps.verify is not None
    account = await steps.verify(way, {field: SecretStr(value)})
    assert account is not None
    return account.identity


async def _exchanged(account: str) -> ExternalCredential:
    """What the sign-up page's end for ``account`` is exchanged for."""
    assert TWO_WAY_CONNECTION_STEPS.exchange is not None
    extras = {ACCOUNT_EXTRA: account, KEY_EXTRA: account_key(account)}
    return await TWO_WAY_CONNECTION_STEPS.exchange("code", extras, {}, None)


@pytest.mark.parametrize(
    ("module", "channel", "connector", "steps", "routes"),
    [
        (
            LINE_CHANNEL_MODULE,
            LINE_CHANNEL,
            LINE_CONNECTOR,
            LINE_CONNECTION_STEPS,
            {"/inbound": "/api/channels/e2e-line/inbound"},
        ),
        (
            TWO_WAY_CHANNEL_MODULE,
            TWO_WAY_CHANNEL,
            TWO_WAY_CHANNEL_CONNECTOR,
            TWO_WAY_CONNECTION_STEPS,
            {"/inbound": "/api/channels/e2e-two-way/inbound", "/signup": "/api/channels/e2e-two-way/signup"},
        ),
    ],
)
async def test_each_module_registers_its_channel_its_steps_and_every_route_its_spec_declares(
    module: str, channel: str, connector: str, steps: ConnectionSteps, routes: dict[str, str]
) -> None:
    app = TaiMCP(name=channel)
    with tai42_app.bound(app), registrations_fresh():
        _, mount = await _loaded(module)
        assert (mount.item_name, {path: mount.resolved_path(path) for path in routes}) == (channel, routes)
        assert connection_steps(connector) is steps
        assert getattr(app.channels.get(channel), "connector_id", None) == connector


async def test_the_sign_up_page_ends_the_flow_with_the_account_it_is_told_and_its_key() -> None:
    with tai42_app.bound(TaiMCP(name="e2e-signup-page")), registrations_fresh():
        loaded, _ = await _loaded(TWO_WAY_CHANNEL_MODULE)
        page = (await loaded.signup_page(_request("GET", b"state=s%22%3E1&account=alice"))).body.decode()
        anew = (await loaded.signup_page(_request("GET", b"state=s&account=alice&key=another+key"))).body.decode()
        assert f'action="{tai42_app.http.hosted_ui().oauth_callback_path}"' in page
    assert 'name="state" value="s&quot;&gt;1"' in page
    assert f'name="{ACCOUNT_EXTRA}" value="alice"' in page
    assert f'name="{KEY_EXTRA}" value="{account_key("alice")}"' in page
    assert page.count("<button>") == 1
    assert f'name="{KEY_EXTRA}" value="another key"' in anew


async def test_a_marked_account_is_refused_at_its_step(store: ProbeStore) -> None:
    with pytest.raises(StepRefusal, match=VERIFY_REFUSAL):
        await _verified(LINE_CONNECTION_STEPS, LINE_WAY, LINE_FIELD, VERIFY_REFUSED_KEY)
    with pytest.raises(ConnectionError, match=UNREACHABLE_TEXT):
        await _verified(LINE_CONNECTION_STEPS, LINE_WAY, LINE_FIELD, VERIFY_UNREACHABLE_KEY)
    with pytest.raises(StepRefusal, match=UNKNOWN_KEY_REFUSAL):
        await _verified(TWO_WAY_CONNECTION_STEPS, TWO_WAY_PASTE_WAY, TWO_WAY_FIELD, "alice")
    with pytest.raises(StepRefusal, match=EXCHANGE_REFUSAL):
        await _exchanged(EXCHANGE_REFUSED_ACCOUNT)
    assert len(store.records(exchange_key(EXCHANGE_REFUSED_ACCOUNT))) == 1


async def test_a_line_s_account_is_read_from_its_key_and_does_not_hold_it() -> None:
    assert await _verified(LINE_CONNECTION_STEPS, LINE_WAY, LINE_FIELD, LINE_KEY) == LINE
    assert LINE_KEY not in LINE


async def test_both_ways_of_the_two_way_channel_answer_one_account(store: ProbeStore) -> None:
    signed_up = await _exchanged("alice")
    assert signed_up.account is not None
    key = signed_up.fields[TWO_WAY_FIELD].get_secret_value()
    pasted = await _verified(TWO_WAY_CONNECTION_STEPS, TWO_WAY_PASTE_WAY, TWO_WAY_FIELD, key)
    assert signed_up.account.identity == pasted == "alice"


@pytest.mark.parametrize(
    ("answers", "refusal"), [([], None), ([PROBE_STANDS], None), (["it", "is closed"], "is closed")]
)
async def test_the_probe_reads_the_last_answer_the_harness_left(
    store: ProbeStore, answers: list[str], refusal: str | None
) -> None:
    for answer in answers:
        await probe_record.push_probe_record(probe_answer_key(LINE), {"value": answer})
    before = time.time()
    assert await probe_refusal(CONNECTION) == refusal
    (read,) = store.records(probe_read_key(LINE))
    assert read["connection_id"] == CONNECTION.id
    assert before <= read["at"] <= time.time()


async def test_a_probe_the_service_does_not_answer_raises(store: ProbeStore) -> None:
    await probe_record.push_probe_record(probe_answer_key(LINE), {"value": PROBE_UNREACHABLE})
    with pytest.raises(ConnectionError):
        await probe_refusal(CONNECTION)


async def test_a_send_goes_out_from_its_connection_and_one_that_refuses_its_key_is_written_on_it(
    store: ProbeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    connections = Connections()
    with tai42_app.bound(TaiMCP(name="e2e-line-sends")), registrations_fresh():
        loaded, _ = await _loaded(LINE_CHANNEL_MODULE)
    channel = loaded.LineChannel()

    def said(text: str, sender: str | None) -> ChannelNotification:
        return ChannelNotification(message=text, recipient="alice", sender_identity=sender)

    with tai42_app.bound(SimpleNamespace(connectors=connections)):  # type: ignore[arg-type]
        outcome = await channel.notify(said("hello", LINE))
        with pytest.raises(ChannelDeliveryError, match=LINE_DEFAULT_CONNECTION_SETTING):
            await channel.notify(said("hello", None))
        monkeypatch.setenv(LINE_DEFAULT_CONNECTION_SETTING, CONNECTION.id)
        picture = MediaItem(kind=MediaKind.IMAGE, url="https://media.test/picture.png")
        pictured = said("hello", None).model_copy(update={"media": [picture]})
        assert (await channel.notify(pictured)).our_identity == LINE
        with pytest.raises(ChannelDeliveryError, match=SEND_REFUSAL) as refused:
            await channel.notify(said(f"hello {REFUSED_SEND_MARK}", LINE))
        with pytest.raises(ChannelDeliveryError, match=RECIPIENT_REFUSAL) as unreached:
            await channel.notify(said(f"hello {REFUSED_RECIPIENT_MARK}", LINE))
        connections.answer = ConnectionRefusal(text="reconnect it")
        with pytest.raises(ChannelAddressError, match="reconnect it"):
            await channel.notify(said("hello", LINE))
    assert not refused.value.retryable
    assert not unreached.value.retryable
    assert connections.errors == [(CONNECTION.id, SEND_REFUSAL)]
    sent = store.records(sends_key(LINE_CONNECTOR, "alice"))
    assert [(record["our_identity"], record["media"]) for record in sent] == [(LINE, []), (LINE, [picture.url])]
    assert sent[0]["message_id"] == (outcome.message_ids or [None])[0]
    assert sent[0]["credential"] == {LINE_FIELD: fingerprint(LINE_KEY)}
    assert len(store.records(reads_key(LINE_CONNECTOR, LINE))) == 4


async def test_a_held_recipient_s_address_is_read_and_answered_once_it_is_released(store: ProbeStore) -> None:
    with tai42_app.bound(TaiMCP(name="e2e-held-address")), registrations_fresh():
        loaded, _ = await _loaded(LINE_CHANNEL_MODULE)
    held = f"{HELD_RECIPIENT_PREFIX}alice"

    with tai42_app.bound(SimpleNamespace(connectors=Connections())):  # type: ignore[arg-type]
        read = asyncio.create_task(loaded.LineChannel().resolve_address(held, LINE))

        async def read_begun() -> bool:
            return bool(store.records(reads_key(LINE_CONNECTOR, LINE)))

        await wait_for_async(read_begun, deadline=5, message="the address was never read")
        assert not read.done()
        await probe_record.push_probe_record(address_release_key(LINE_CONNECTOR, held), {"value": "released"})
        address = await read
    assert (address.our_identity, address.address) == (LINE, held)


def _request(method: str, query: bytes = b"", body: bytes = b"", secret: str = DOOR_SECRET) -> Request:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": "/",
        "query_string": query,
        "headers": [(DOOR_SECRET_HEADER.lower().encode(), secret.encode())],
    }
    return Request(scope, receive)


async def _post(secret: str = DOOR_SECRET, **post: str) -> tuple[int, str | None]:
    """What the line's door answers ``post``: the status, and where it ended."""
    body = json.dumps({"account": LINE, "message_id": "m1", "client_address": "alice", "text": "hi", **post}).encode()
    answer = await receive_post(
        _request("POST", body=body, secret=secret),
        channel=LINE_CHANNEL,
        connector_id=LINE_CONNECTOR,
        out_of_use=(OUT_OF_USE_EVENT, OUT_OF_USE_TEXT),
    )
    return answer.status_code, json.loads(bytes(answer.body)).get("ended")


async def test_a_door_refuses_a_long_body_and_a_wrong_secret_before_it_reads_a_connection(
    app: SimpleNamespace, store: ProbeStore
) -> None:
    assert (await _post(text="x" * DOOR_BODY_BYTES_MAX))[0] == 413
    assert (await _post(secret="another"))[0] == 401
    assert store.records(reads_key(LINE_CONNECTOR, LINE)) == []


async def test_a_door_post_ends_at_its_step(app: SimpleNamespace) -> None:
    assert await _post(account="line-unknown") == (200, "no_connection")
    app.channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    assert await _post() == (200, "answered")
    assert await _post() == (200, "repeated")
    assert app.conversations.accept_calls == []
    app.channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    assert await _post(message_id="m2") == (200, "accepted")
    assert [call["our_identity"] for call in app.conversations.accept_calls] == [LINE]
    app.conversations.accept_error = LookupError("no route")
    assert await _post(message_id="m3") == (200, "no_route")
    app.connectors.answer = ConnectionRefusal(text="reconnect it")
    assert await _post(message_id="m4") == (200, "no_connection")


async def test_the_event_that_takes_the_line_out_of_use_is_written_on_its_connection(app: SimpleNamespace) -> None:
    assert await _post(event="line_renamed") == (200, "event")
    assert app.connectors.errors == []
    assert await _post(event=OUT_OF_USE_EVENT) == (200, "event")
    assert app.connectors.errors == [(CONNECTION.id, OUT_OF_USE_TEXT)]


async def test_the_tool_answers_the_line_it_was_given_and_never_its_credential(store: ProbeStore) -> None:
    with tai42_app.bound(TaiMCP(name="e2e-line-user")), registrations_fresh():
        import_or_reload_package(LINE_USER_MODULE)
        with bound_call_connection(CONNECTION):
            answer = await sys.modules[LINE_USER_MODULE].e2e_line_account()
    assert answer == {"account_identity": LINE, "details": CONNECTION.details}
    assert store.records(tool_credential_key(LINE)) == [
        {"connection_id": CONNECTION.id, "credential": fingerprint(LINE_KEY)}
    ]
