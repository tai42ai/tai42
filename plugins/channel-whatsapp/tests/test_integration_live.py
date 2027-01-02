"""Live integration tests against the real WhatsApp API (outbound only).

Run with ``pytest -m integration``. The number the tests send from is the default connection, its
facts and token read from the ``WHATSAPP_LIVE_*`` variables; the deployment's own settings are the
environment's ``CHANNEL_WHATSAPP_*``. A selected test fails, naming each variable it needs that is
unset. Only the outbound Graph calls are live; the correlation store is
the in-memory fake, except in the endpoint leg, which writes to the host's store
(``CHANNEL_WHATSAPP_REDIS_URL``) so the host's data endpoint, at ``TAI_PUBLIC_BASE_URL``, can serve
the Flow it sends.
The flow legs create and publish Flows on the WABA ``WHATSAPP_LIVE_WABA_ID`` names. The
lifecycle probes clean up every Flow they create, however the probe ends: a draft is deleted, and a
published one is deprecated (Meta never deletes a published Flow, so a deprecated probe Flow stays
listed on the WABA).
"""

from __future__ import annotations

import base64
import json
import os
import random
import struct
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import httpx
import pytest
from tai42_contract.channels import ChannelDeliveryError, SendOutcome
from tai42_kit.clients import client_ctx as kit_client_ctx
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_channel_whatsapp import WhatsAppChannel
from tai42_channel_whatsapp.channel.forms import send_form_ask_flow
from tai42_channel_whatsapp.channel.recipients import canonical_wa_id
from tai42_channel_whatsapp.client import send_message
from tai42_channel_whatsapp.connection import SendingNumber, graph_call, sending_number
from tai42_channel_whatsapp.deployment import door_address, keep_mount_base
from tai42_channel_whatsapp.flow_assets import FlowCreateResult, create_flow, delete_flow, list_flows, publish_flow
from tai42_channel_whatsapp.flow_pictures import _PICTURE_MAX_BYTES
from tai42_channel_whatsapp.flow_token import AskFormToken
from tai42_channel_whatsapp.flows import build_form_flow
from tai42_channel_whatsapp.flows_data_budget import _PICTURED_DATA_MAX_BYTES
from tai42_channel_whatsapp.flows_resolve import slot_datanames
from tai42_channel_whatsapp.flows_send_data import build_flow_data
from tai42_channel_whatsapp.settings import whatsapp_settings

from .conftest import CONNECTION_ID, MOUNT_BASE, FakeRedis, make_connection, make_delivery

_ENV_KEYS = (
    "WHATSAPP_LIVE_ACCESS_TOKEN",
    "WHATSAPP_LIVE_PHONE_NUMBER_ID",
    "CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS",
)


# The live tests reach the real service, so the network block is lifted for them.
pytestmark = [pytest.mark.integration, pytest.mark.enable_socket]


def _require_env(*keys: str, why: str) -> None:
    """Fail the calling test unless every variable of ``keys`` is set; the failure names each unset one and ``why``."""
    unset = [key for key in keys if not os.environ.get(key)]
    if unset:
        pytest.fail(f"{', '.join(unset)} not set: {why}; deselect it with -m 'not integration'", pytrace=False)


class _LiveHttpx:
    """One-shot real ``httpx.AsyncClient`` per call — the live stand-in for the pooled client."""

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        async with httpx.AsyncClient(trust_env=False, timeout=30.0) as client:
            return await client.get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        async with httpx.AsyncClient(trust_env=False, timeout=30.0) as client:
            return await client.post(url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        async with httpx.AsyncClient(trust_env=False, timeout=30.0) as client:
            return await client.delete(url, **kwargs)


@pytest.fixture(autouse=True)
def live_clients(stub_app, monkeypatch: pytest.MonkeyPatch):
    _require_env(*_ENV_KEYS, why="this integration test sends through the WhatsApp account they name")
    # The operator's real env must win over any cached test settings, and the
    # send path must reach the real API (the correlation store stays in-memory).
    monkeypatch.setenv("CHANNEL_WHATSAPP_DEFAULT_CONNECTION", CONNECTION_ID)
    reset_all_settings()
    stub_app.connectors.hold(
        make_connection(
            phone_number_id=os.environ["WHATSAPP_LIVE_PHONE_NUMBER_ID"],
            waba_id=os.environ.get("WHATSAPP_LIVE_WABA_ID", ""),
            access_token=os.environ["WHATSAPP_LIVE_ACCESS_TOKEN"],
        )
    )
    stub_app.http.public_url = os.environ.get("TAI_PUBLIC_BASE_URL")
    keep_mount_base(MOUNT_BASE)
    stub_app.clients.by_class[HttpxClient] = _LiveHttpx()
    stub_app.clients.by_class[RedisClient] = FakeRedis()
    yield
    reset_all_settings()


@pytest.fixture
def _waba() -> None:
    _require_env("WHATSAPP_LIVE_WABA_ID", why="this integration test creates its Flows on that WABA")


@pytest.fixture
def _flow_endpoint() -> None:
    _require_env(
        "WHATSAPP_LIVE_WABA_ID",
        "CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY",
        "TAI_PUBLIC_BASE_URL",
        why="this integration test creates a Flow the host's data endpoint serves",
    )


async def test_send_message_returns_a_wamid_and_the_recipient_wa_id():
    sent = await send_message(
        await sending_number(None),
        whatsapp_settings().allowed_recipients[0],
        body="tai42-channel-whatsapp live smoke: send_message",
    )

    assert sent.wamid.startswith("wamid.")
    assert sent.wa_id.isdigit()


async def test_full_deliver_reaches_the_configured_human(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://in-memory-fake/0")
    reset_all_settings()

    settings = whatsapp_settings()
    await WhatsAppChannel().deliver(
        make_delivery(
            recipient=settings.allowed_recipients[0],
            question="tai42-channel-whatsapp live smoke: full deliver — reply is not expected.",
        )
    )


@pytest.mark.usefixtures(_waba.__name__)
async def test_stepped_prefilled_form_creates_publishes_and_sends(monkeypatch: pytest.MonkeyPatch):
    # The vendor authority for the publishable Flow JSON shape: a two-page prefilled form
    # carrying a TextInput, a Dropdown with per-send options, AND an OptIn boolean,
    # delivered through the real Graph API. deliver() runs build_form_flow →
    # resolve_flow_id → a real create + publish, then the send. It SUCCEEDS only if the
    # create returned no validation_errors (else resolve_flow_id raises and deletes the
    # draft), the publish returned 200, and Meta accepted the send — proof that a screen
    # id with a digit and a control-level init-value inside a Form are both gone, across
    # every control type, the boolean included, and the prefill reaches the recipient.
    from tai42_contract.interactions.models import FieldElement, FormData, FormOption, FormPage

    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://in-memory-fake/0")
    reset_all_settings()
    settings = whatsapp_settings()

    schema = {
        "type": "object",
        "properties": {
            "note": {"type": "string", "title": "Note"},
            "tier": {"type": "string", "title": "Tier"},
            "agree": {"type": "boolean", "title": "Agree"},
        },
        "required": ["note"],
    }
    data = FormData(
        values={"note": "prefilled", "tier": "gold", "agree": True},
        options={"tier": [FormOption(value="gold", label="Gold"), FormOption(value="silver", label="Silver")]},
    )
    pages = [
        FormPage(
            title="Details", elements=[FieldElement(kind="field", name="note"), FieldElement(kind="field", name="tier")]
        ),
        FormPage(title="Confirm", elements=[FieldElement(kind="field", name="agree")]),
    ]

    await WhatsAppChannel().deliver(
        make_delivery(
            recipient=settings.allowed_recipients[0],
            answer_format="form",
            schema=schema,
            data=data,
            pages=pages,
            question="tai42-channel-whatsapp live smoke: stepped prefilled form — reply is not expected.",
        )
    )


def _probe_flow_json() -> dict[str, Any]:
    """A publishable static Flow for the lifecycle probes, from the plugin's own renderer."""
    flow_json, _ = build_form_flow({"type": "object", "properties": {"note": {"type": "string"}}})
    return flow_json


def _probe_name() -> str:
    return f"tai42-live-probe-{uuid4().hex}"


class _ProbeFlows:
    """The Flows one live probe created on the WABA, each with the state the probe left it in."""

    def __init__(self, number: SendingNumber, api_base_url: str) -> None:
        self._number = number
        self._api_base_url = api_base_url
        self._states: dict[str, str] = {}

    async def create(
        self, name: str, flow_json: dict[str, Any] | None = None, endpoint_uri: str | None = None
    ) -> FlowCreateResult:
        created = await create_flow(
            self._number, name=name, flow_json=flow_json or _probe_flow_json(), endpoint_uri=endpoint_uri
        )
        self._states[created.flow_id] = "DRAFT"
        return created

    async def publish(self, flow_id: str) -> None:
        await publish_flow(self._number, flow_id)
        self._states[flow_id] = "PUBLISHED"

    async def deprecate(self, flow_id: str) -> None:
        await graph_call(self._number, f"{self._api_base_url}/{flow_id}/deprecate", {}, asked="the flow deprecate")
        self._states[flow_id] = "DEPRECATED"

    async def delete(self, flow_id: str) -> None:
        await delete_flow(self._number, flow_id)
        del self._states[flow_id]

    async def clean_up(self) -> None:
        """Delete every draft and deprecate every published Flow; raise naming each one that failed."""
        failures: list[str] = []
        for flow_id, state in list(self._states.items()):
            try:
                if state == "DRAFT":
                    await self.delete(flow_id)
                elif state == "PUBLISHED":
                    await self.deprecate(flow_id)
            except ChannelDeliveryError as exc:
                failures.append(f"{flow_id} ({state}): {exc}")
        if failures:
            raise AssertionError("live probe could not clean up its flows: " + "; ".join(failures))


@asynccontextmanager
async def _probe_flows() -> AsyncIterator[_ProbeFlows]:
    """A probe's Flow tracker, cleaned up in a ``finally`` whether the probe passed or failed."""
    flows = _ProbeFlows(await sending_number(None), whatsapp_settings().api_base_url)
    try:
        yield flows
    finally:
        await flows.clean_up()


@pytest.mark.usefixtures(_waba.__name__)
async def test_flow_list_page_shape_and_after_cursor_paging():
    # Meta's documented list shape: ``data[]`` of ``{id, name, status}`` and ``paging.cursors.after``;
    # ``next`` is present only while another page follows, and that page is reached by ``after``.
    number = await sending_number(None)
    url = f"{whatsapp_settings().api_base_url}/{number.waba_id}/flows"

    first = (await graph_call(number, url, asked="the flow list", method="get")).json()
    assert isinstance(first["data"], list)
    for item in first["data"]:
        assert {"id", "name", "status"} <= set(item)
    if "next" in first.get("paging", {}):
        after = first["paging"]["cursors"]["after"]
        second = (await graph_call(number, url, asked="the flow list", method="get", params={"after": after})).json()
        assert isinstance(second["data"], list)
        assert {item["id"] for item in second["data"]}.isdisjoint({item["id"] for item in first["data"]})

    flows = await list_flows(number)
    assert {flow.flow_id for flow in flows} >= {item["id"] for item in first["data"]}


@pytest.mark.usefixtures(_waba.__name__)
async def test_create_under_a_published_flow_name_is_refused_as_not_unique():
    # A create under a name a PUBLISHED Flow holds answers HTTP 400, code 100, titled
    # "Flow name is not unique" (an ``error_subcode`` rides along; nothing here depends on it).
    name = _probe_name()
    async with _probe_flows() as flows:
        created = await flows.create(name)
        assert created.validation_errors == []
        await flows.publish(created.flow_id)

        with pytest.raises(ChannelDeliveryError) as excinfo:
            await flows.create(name)

    assert "HTTP 400" in str(excinfo.value)
    assert "code=100" in str(excinfo.value)
    assert "Flow name is not unique" in str(excinfo.value)


async def _recreate_outcome(flows: _ProbeFlows, name: str) -> str:
    """Create again under ``name`` and say whether Meta took the name or refused it as not unique."""
    try:
        again = await flows.create(name)
    except ChannelDeliveryError as exc:
        refusal = str(exc)
    else:
        return f"free: created draft {again.flow_id}"
    assert "Flow name is not unique" in refusal
    return f"reserved: {refusal}"


@pytest.mark.usefixtures(_waba.__name__)
async def test_create_under_a_deprecated_flow_name_outcome(record_property):
    # Whether a DEPRECATED Flow still reserves its name is not in Meta's docs. This probe
    # publishes and deprecates a Flow, re-creates under its name, and records which way
    # Meta answers: a new draft (the name is free) or the name-not-unique refusal.
    name = _probe_name()
    async with _probe_flows() as flows:
        created = await flows.create(name)
        await flows.publish(created.flow_id)
        await flows.deprecate(created.flow_id)
        record_property("deprecated_name_outcome", await _recreate_outcome(flows, name))


@pytest.mark.usefixtures(_waba.__name__)
async def test_create_under_a_deleted_draft_name_outcome(record_property):
    # The resolve deletes a DRAFT found under a Flow's name and then creates under that name,
    # which holds only if deleting the draft frees its name. This probe creates a draft,
    # deletes it, re-creates under the same name, and records which way Meta answers.
    name = _probe_name()
    async with _probe_flows() as flows:
        created = await flows.create(name)
        await flows.delete(created.flow_id)
        record_property("deleted_draft_name_outcome", await _recreate_outcome(flows, name))


# --- the declared shapes on a live Flow -------------------------------------------------

# Every shape family the Flow draws natively (required on a CalendarPicker date, a pattern with its
# helper text, the whole-number pattern on an integer, the platform regex on a time) and one each
# that only the data endpoint checks (an email format, a number bound), with every control binding
# its ``error-message`` and a merged range binding its one error object.
_SHAPED_LIVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {"type": "string", "title": "Code", "pattern": "^[0-9]{4}$"},
        "count": {"type": "integer", "title": "Count"},
        "at": {"type": "string", "title": "Time", "format": "time"},
        "on": {"type": "string", "title": "Day", "format": "date"},
        "start": {"type": "string", "title": "From", "format": "date"},
        "end": {"type": "string", "title": "To", "format": "date", "rangeStart": "start", "maxDays": 5},
        "email": {"type": "string", "title": "Email address", "format": "email"},
        "level": {"type": "integer", "title": "Level", "minimum": 1},
    },
    "required": ["code", "on", "email"],
}


@pytest.mark.usefixtures(_waba.__name__)
async def test_native_shapes_publish_without_validation_errors():
    # The vendor authority for the native shape attributes: a static Flow carrying a TextInput
    # ``pattern`` with its helper text, an integer's whole-number pattern, a time's regex pattern, a
    # single-mode CalendarPicker with ``required``, and an ``error-message`` bound to an empty
    # ``__err`` key on every control, created as a draft — Meta returns its validation errors for any
    # attribute it refuses.
    native = {
        "type": "object",
        "properties": {key: _SHAPED_LIVE_SCHEMA["properties"][key] for key in ("code", "count", "at", "on")},
        "required": ["code", "on"],
    }
    flow_json, _ = build_form_flow(native)
    assert "data_api_version" not in flow_json
    async with _probe_flows() as flows:
        created = await flows.create(_probe_name(), flow_json)
        assert created.validation_errors == []


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_boolean_review_readback_publishes_without_validation_errors():
    # The vendor authority for the review readback of a boolean: an ``If`` on the boolean's ``__val``
    # carrier at the screen's top level, each branch one literal ``TextBody`` with the caller's word,
    # created as a draft — Meta returns its validation errors for any shape it refuses.
    schema = {
        "type": "object",
        "properties": {"agree": {"type": "boolean", "title": "Agree"}, "note": {"type": "string"}},
    }
    pages = [
        {
            "title": "Ask",
            "elements": [{"kind": "field", "name": "agree"}, {"kind": "field", "name": "note"}],
            "kind": "input",
        },
        {"title": "Check", "elements": [], "kind": "review"},
    ]
    flow_json, _ = build_form_flow(schema, pages, boolean_words={"agree": ("Si", "No")})
    async with _probe_flows() as flows:
        created = await flows.create(_probe_name(), flow_json)
        assert created.validation_errors == []


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_merged_range_publishes_without_validation_errors():
    # The vendor authority for a merged range pair's error text: a static Flow whose one range-mode
    # CalendarPicker binds its ``error-message`` to one screen-data object ``{start-date, end-date}``,
    # created as a draft — Meta returns its validation errors for any shape it refuses.
    pair = {
        "type": "object",
        "properties": {key: _SHAPED_LIVE_SCHEMA["properties"][key] for key in ("start", "end")},
        "required": ["start", "end"],
    }
    flow_json, _ = build_form_flow(pair)
    assert "data_api_version" not in flow_json
    async with _probe_flows() as flows:
        created = await flows.create(_probe_name(), flow_json)
        assert created.validation_errors == []


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_bounded_date_publishes_without_validation_errors():
    # The vendor authority for a date bound drawn from screen data: a single-mode CalendarPicker and a
    # merged range-mode one each binding ``min-date``, ``max-date``, ``unavailable-dates`` and
    # ``include-days`` to their declared carriers, the range on a later screen so the navigate payload
    # forwards them, created as a draft — Meta returns its validation errors for any binding it refuses.
    bounds = {"minDate": "2026-01-01", "maxDate": "2026-12-31", "unavailableDates": ["2026-07-04", "sunday"]}
    schema = {
        "type": "object",
        "properties": {
            "on": {**_SHAPED_LIVE_SCHEMA["properties"]["on"], **bounds},
            "start": {**_SHAPED_LIVE_SCHEMA["properties"]["start"], **bounds},
            "end": _SHAPED_LIVE_SCHEMA["properties"]["end"],
        },
        "required": ["on", "start", "end"],
    }
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "on"}], "kind": "input"},
        {
            "title": "Second",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
    ]
    flow_json, _ = build_form_flow(schema, pages)
    assert "data_api_version" not in flow_json
    async with _probe_flows() as flows:
        created = await flows.create(_probe_name(), flow_json)
        assert created.validation_errors == []


@pytest.mark.usefixtures(_flow_endpoint.__name__)
async def test_a_multi_value_visible_when_publishes_without_validation_errors():
    # The vendor authority for a field shown for several values of its controller: one Dropdown and
    # one CalendarPicker drawn per case, each case under its own ``If`` on one value, and a field
    # chained under the Dropdown's cases — on one screen (a ``${form.…}`` controller) and with the
    # controller on an earlier screen (a ``${data.…}`` carrier). Each is an endpoint-driven Flow whose
    # payloads carry one plain reference per case, created as a draft against the configured data
    # endpoint — Meta returns its validation errors for anything it refuses.
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "title": "Kind", "enum": ["a", "b", "c"]},
            "target": {"type": "string", "title": "Target", "visibleWhen": {"field": "kind", "in": ["a", "b"]}},
            "day": {
                "type": "string",
                "title": "Day",
                "format": "date",
                "visibleWhen": {"field": "kind", "in": ["a", "c"]},
            },
            "note": {"type": "string", "title": "Note", "visibleWhen": {"field": "target", "equals": "x"}},
        },
        "required": ["kind", "target", "day"],
    }
    two_pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "kind"}], "kind": "input"},
        {
            "title": "Second",
            "elements": [
                {"kind": "field", "name": "target"},
                {"kind": "field", "name": "day"},
                {"kind": "field", "name": "note"},
            ],
            "kind": "input",
        },
    ]
    layouts = [build_form_flow(schema, pages, option_fields={"target"})[0] for pages in (None, two_pages)]
    endpoint_uri = door_address("/flow-data")
    async with _probe_flows() as flows:
        for flow_json in layouts:
            assert flow_json["data_api_version"] == "3.0"
            created = await flows.create(_probe_name(), flow_json, endpoint_uri=endpoint_uri)
            assert created.validation_errors == []


@pytest.fixture
async def host_store(stub_app, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    _require_env(
        "CHANNEL_WHATSAPP_REDIS_URL",
        why="this integration test writes the form's sidecar to the store the host's data endpoint reads",
    )
    # The correlation store this process writes is the host's real one: the kit's pooled Redis client
    # opened from ``CHANNEL_WHATSAPP_REDIS_URL`` (and its sibling connection settings), exactly as the
    # host opens it. Every other client stays the test's stub.
    stubbed = stub_app.clients.client_ctx

    def client_ctx(client_cls: type, settings: Any = None, **kwargs: Any) -> Any:
        if client_cls is RedisClient:
            return kit_client_ctx(RedisClient, settings, **kwargs)
        return stubbed(client_cls, settings, **kwargs)

    monkeypatch.setattr(stub_app.clients, "client_ctx", client_ctx)
    yield
    await release_loop_bound_resources()


@pytest.mark.usefixtures(_flow_endpoint.__name__)
async def test_shape_checked_form_publishes_endpoint_driven_and_sends(host_store, record_property):
    # The whole shape-checked form delivered through the real Graph API, published endpoint-driven
    # against the configured data endpoint (served by this plugin on the host), with the form's
    # sidecar written to the host's own store so its data endpoint serves every screen. deliver()
    # SUCCEEDS only if Meta created the Flow with no validation errors (the range control's one
    # ``error-message`` binding to its error object included), published it, and accepted the send.
    # What the person reads on each failure is then observed on the phone and recorded beside the run:
    # the native refusals (an empty required field; a pattern mismatch; whether the email/phone
    # keyboards refuse on their own), that native checks run before a ``data_exchange`` footer, that a
    # same-screen refusal keeps the person on the screen with the bound ``error-message`` showing its
    # sentence and an empty one showing nothing, the longest dynamic error text shown whole, and that
    # every control keeps what the person typed after a refusal (the refusal carries the screen's whole
    # data, each control's ``__init`` set to the value the person left in it). The final submit reaches
    # a host that holds no parked ask for this probe's interaction, so what follows the submit is not
    # part of this leg.
    settings = whatsapp_settings()
    delivery = make_delivery(
        recipient=settings.allowed_recipients[0],
        answer_format="form",
        schema=_SHAPED_LIVE_SCHEMA,
        question="tai42-channel-whatsapp live probe: shape-checked form — fill it with bad values first.",
    )
    await WhatsAppChannel().deliver(delivery)
    record_property("shape_probe_interaction", delivery.interaction_id)
    record_property(
        "shape_probe_observe",
        "empty required text; pattern mismatch on Code; dhdhdh in the email keyboard; 0 in Level; "
        "a same-screen refusal; an empty error-message on every clean field; every typed value kept after it",
    )


# --- display blocks bound to screen data, and pictures ------------------------------------


def _png(side: int, seed: int = 0) -> bytes:
    """A real ``side`` x ``side`` RGB PNG of noise pixels, stored uncompressed so its size follows ``side``."""
    noise = random.Random(seed).randbytes(side * side * 3)
    rows = b"".join(b"\x00" + noise[row * side * 3 : (row + 1) * side * 3] for row in range(side))

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    header = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 0)) + chunk(b"IEND", b"")


def _b64(picture: bytes) -> str:
    return base64.b64encode(picture).decode("ascii")


# A 1x1 GIF: a picture in a format other than JPEG or PNG.
_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)

_NOTE_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"note": {"type": "string", "title": "Note"}}}

_SLOT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"note": {"type": "string", "title": "Note"}, "agree": {"type": "boolean", "title": "Agree"}},
}


def _slotted_pages(picture: str) -> list[dict[str, Any]]:
    """Two pages: a static picture and three slotted blocks on the first, a slotted body on the second."""
    return [
        {
            "title": "Overview",
            "elements": [
                {"kind": "image", "src": picture, "alt": "Chart"},
                {"kind": "heading", "slot": "total", "text": "Total 42"},
                {"kind": "body", "slot": "preview", "text": "Preview"},
                {"kind": "image", "slot": "chart", "src": picture, "alt": "Chart"},
                {"kind": "field", "name": "note"},
            ],
            "kind": "input",
        },
        {
            "title": "Confirm",
            "elements": [{"kind": "body", "slot": "tier"}, {"kind": "field", "name": "agree"}],
            "kind": "input",
        },
    ]


def _picture_pages(*pictures: str) -> list[dict[str, Any]]:
    """One page drawing each of ``pictures`` as a static image, ahead of one text field."""
    display = [{"kind": "image", "src": picture, "alt": "Chart"} for picture in pictures]
    return [{"title": "Pictures", "elements": [*display, {"kind": "field", "name": "note"}], "kind": "input"}]


async def _create_outcome(flows: _ProbeFlows, flow_json: dict[str, Any]) -> str:
    """Create ``flow_json`` as a draft and say whether Meta accepted it, listed validation errors, or refused it."""
    try:
        created = await flows.create(_probe_name(), flow_json)
    except ChannelDeliveryError as exc:
        return f"refused: {exc}"
    if created.validation_errors:
        return f"validation errors: {created.validation_errors}"
    return f"accepted: draft {created.flow_id}"


@pytest.mark.usefixtures(_waba.__name__)
async def test_display_blocks_bound_to_screen_data_publish_without_validation_errors():
    # The vendor authority for display blocks bound to screen data: a static two-page Flow whose entry
    # screen draws a static picture as bare base64, a ``TextHeading``, a ``TextBody`` and an ``Image``
    # each reading ``${data.<slot>}`` declared ``{"type": "string", "__example__": ""}``, and which also
    # declares the second page's slot, drawn by none of its components and forwarded only by its
    # navigate payload, created as a draft — Meta returns its validation errors for anything it refuses.
    pages = _slotted_pages(_b64(_png(8)))
    keys = slot_datanames(pages)
    flow_json, _ = build_form_flow(_SLOT_SCHEMA, pages)
    entry = flow_json["screens"][0]
    assert entry["data"][keys["chart"]] == {"type": "string", "__example__": ""}
    *drawn, footer = entry["layout"]["children"]
    assert f"${{data.{keys['chart']}}}" in json.dumps(drawn)
    assert f"${{data.{keys['tier']}}}" not in json.dumps(drawn)
    assert footer["on-click-action"]["payload"][keys["tier"]] == f"${{data.{keys['tier']}}}"
    async with _probe_flows() as flows:
        created = await flows.create(_probe_name(), flow_json)
        assert created.validation_errors == []


@pytest.mark.usefixtures(_flow_endpoint.__name__)
async def test_endpoint_driven_display_slots_publish_without_validation_errors():
    # The same display blocks on an endpoint-driven Flow (an email field only the data endpoint
    # checks), whose ``data_exchange`` payloads forward every later page's slot as ``${data.<slot>}``,
    # created as a draft against the configured data endpoint — Meta returns its validation errors
    # for anything it refuses.
    schema = {
        "type": "object",
        "properties": {**_SLOT_SCHEMA["properties"], "email": {"type": "string", "title": "Email", "format": "email"}},
    }
    pages = _slotted_pages(_b64(_png(8)))
    pages[0]["elements"].append({"kind": "field", "name": "email"})
    flow_json, _ = build_form_flow(schema, pages)
    assert flow_json["data_api_version"] == "3.0"
    tier = slot_datanames(pages)["tier"]
    assert f"${{data.{tier}}}" in json.dumps(flow_json["screens"][0]["layout"]["children"][-1])
    async with _probe_flows() as flows:
        created = await flows.create(_probe_name(), flow_json, endpoint_uri=door_address("/flow-data"))
        assert created.validation_errors == []


async def _deliver_slotted_form(
    monkeypatch: pytest.MonkeyPatch, picture: bytes, heading: str, question: str
) -> SendOutcome:
    # A two-page static form whose slotted picture and heading start from the send's data, delivered
    # through the real Graph API; the outcome of the send.
    from tai42_contract.interactions.models import DisplayBlock, FieldElement, FormPage

    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://in-memory-fake/0")
    reset_all_settings()
    pages = [
        FormPage(
            title="Overview",
            elements=[
                DisplayBlock(kind="image", slot="chart", src=_b64(picture), alt="Chart"),
                DisplayBlock(kind="heading", slot="total", text=heading),
                FieldElement(kind="field", name="note"),
            ],
        ),
        FormPage(
            title="Confirm",
            elements=[
                DisplayBlock(kind="body", slot="preview", text="Preview"),
                FieldElement(kind="field", name="agree"),
            ],
        ),
    ]
    return await WhatsAppChannel().deliver(
        make_delivery(
            recipient=whatsapp_settings().allowed_recipients[0],
            answer_format="form",
            schema=_SLOT_SCHEMA,
            pages=pages,
            question=question,
        )
    )


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_slotted_picture_form_sends_with_its_picture_in_the_send_data(
    monkeypatch: pytest.MonkeyPatch, record_property
):
    # deliver() SUCCEEDS only if Meta published the Flow and accepted a send whose
    # ``flow_action_payload.data`` carries the slotted picture as base64 and the slots' start texts.
    # What the person reads is then observed on the phone and recorded beside the run.
    outcome = await _deliver_slotted_form(
        monkeypatch, _png(8), "Total 42", "tai42-channel-whatsapp live probe: slotted picture form — open it."
    )
    assert outcome.message_ids[0].startswith("wamid.")
    record_property(
        "slotted_form_observe",
        "page 1 draws the 8x8 noise picture and reads 'Total 42'; page 2 reads 'Preview' (forwarded by navigate)",
    )


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_slotted_picture_at_the_size_cap_sends(monkeypatch: pytest.MonkeyPatch):
    # Meta accepts a send whose data carries one slotted picture just under the plugin's picture size cap.
    picture = _png(310, seed=1)
    assert len(picture) <= _PICTURE_MAX_BYTES
    outcome = await _deliver_slotted_form(
        monkeypatch, picture, "Total 42", "tai42-channel-whatsapp live probe: picture at the size cap."
    )
    assert outcome.message_ids[0].startswith("wamid.")


@pytest.mark.usefixtures(_waba.__name__)
async def test_an_over_length_slotted_heading_send_outcome(monkeypatch: pytest.MonkeyPatch, record_property):
    # A slotted heading's start text rides the send's data, where Meta's create-time length check
    # never sees it. This probe sends one longer than a ``TextHeading`` draws and records Meta's
    # answer; what the phone shows (the whole text, a cut one, or nothing) is observed and recorded.
    heading = "Acme total " * 12
    try:
        outcome = await _deliver_slotted_form(
            monkeypatch, _png(8), heading, "tai42-channel-whatsapp live probe: over-length heading — open it."
        )
    except ChannelDeliveryError as exc:
        record_property("long_heading_send_outcome", f"refused: {exc}")
    else:
        record_property("long_heading_send_outcome", f"accepted: {outcome.message_ids}")
        record_property("long_heading_observe", f"page 1 heading of {len(heading)} characters: whole, cut or blank")


@pytest.mark.usefixtures(_waba.__name__)
async def test_pictured_data_over_the_documented_payload_figure_send_outcome(
    monkeypatch: pytest.MonkeyPatch, record_property
):
    # Meta documents 1 Mb as the total data channel payload; the plugin refuses pictured data above
    # it before sending. This probe drives the plugin's sender past that refusal with three slotted
    # pictures each within the picture cap and records whether Meta accepts the send.
    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://in-memory-fake/0")
    reset_all_settings()
    pictures = [_png(310, seed=seed) for seed in range(3)]
    assert all(len(picture) <= _PICTURE_MAX_BYTES for picture in pictures)
    display = [{"kind": "image", "slot": f"chart{n}", "src": _b64(p), "alt": "Chart"} for n, p in enumerate(pictures)]
    pages = [{"title": "Pictures", "elements": [*display, {"kind": "field", "name": "note"}], "kind": "input"}]
    data = build_flow_data(_NOTE_SCHEMA, {}, {}, pages)
    assert len(json.dumps(data, separators=(",", ":")).encode("utf-8")) > _PICTURED_DATA_MAX_BYTES
    number = await sending_number(None)
    recipient = whatsapp_settings().allowed_recipients[0]
    try:
        sent = await send_form_ask_flow(
            number,
            to=recipient,
            body_text="tai42-channel-whatsapp live probe: pictured data over 1 Mb.",
            token=AskFormToken(number.phone_number_id, canonical_wa_id(recipient), _probe_name()),
            schema=_NOTE_SCHEMA,
            pages=pages,
            values={},
            options={},
        )
    except ChannelDeliveryError as exc:
        record_property("over_payload_send_outcome", f"refused: {exc}")
    else:
        record_property("over_payload_send_outcome", f"accepted: {sent.wamid}")


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_picture_over_the_recommended_size_create_outcome(record_property):
    # Meta recommends pictures "up to 300kb" without saying what it does above. This probe creates a
    # draft drawing a larger static picture and records whether Meta accepts it, lists validation
    # errors, or refuses the create.
    picture = _png(380)
    assert len(picture) > _PICTURE_MAX_BYTES
    flow_json, _ = build_form_flow(_NOTE_SCHEMA, _picture_pages(_b64(picture)))
    async with _probe_flows() as flows:
        record_property("over_size_picture_create_outcome", await _create_outcome(flows, flow_json))


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_picture_in_another_format_create_outcome(record_property):
    # Meta draws JPEG and PNG. This probe creates a draft drawing a GIF and records whether Meta
    # accepts it, lists validation errors, or refuses the create.
    flow_json, _ = build_form_flow(_NOTE_SCHEMA, _picture_pages(_b64(_GIF)))
    async with _probe_flows() as flows:
        record_property("other_format_picture_create_outcome", await _create_outcome(flows, flow_json))


@pytest.mark.usefixtures(_waba.__name__)
async def test_a_fourth_picture_on_a_screen_create_outcome(record_property):
    # Meta documents at most three images per screen without saying how a fourth is answered. This
    # probe creates a draft drawing four and records whether Meta accepts it, lists validation
    # errors, or refuses the create.
    picture = _b64(_png(8))
    flow_json, _ = build_form_flow(_NOTE_SCHEMA, _picture_pages(*[picture] * 4))
    async with _probe_flows() as flows:
        record_property("fourth_picture_create_outcome", await _create_outcome(flows, flow_json))
