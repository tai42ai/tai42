"""The fake-channel end-to-end loop, offline: ``ask(channel=...)``
delivers through a registered channel, the human's answer is POSTed as
``{"answer": <value>}`` to the recorded ``callback_url`` (whose route validates it
against the stored format), and the blocked caller returns the typed value —
deliver -> answer at the callback route -> claim -> resume, proven
with no network and no external stack.

Handlers are driven directly (the router-test pattern); Redis is the shared
in-memory fake, wired at the doors', the claim's and the ask's ``client_ctx``
seams so the blocked ``ask`` caller and the callback door share one store.
"""

from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel
from tai42_contract.channels import ChannelDelivery, ChannelDeliveryError, ChannelInputError, SendOutcome
from tai42_contract.hooks import TopicVerifierBinding
from tai42_contract.interactions import (
    MEDIA_ROUTE_PREFIX,
    AskAnswer,
    MediaItem,
    SuspendedInteraction,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, condition_holds_within_bound, in_virtual_time, poll_until

from tai42_skeleton.interactions import callback_claim, continuation_due, continuation_frame
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions.ask.delivery import DELIVERY_FAILED_EVENT_TOPIC
from tai42_skeleton.interactions.ask.errors import InteractionTimeoutError
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.interactions import pending_frame
from tai42_skeleton.routers import interactions as router

from .._deployment_settings import set_public_base_url
from .._fakes.addressing_channels import DeliverOnlyChannel
from .._fakes.hooks_manager import RecordingHooksManager
from .._http_responses import response_data
from .._interaction_doors import wire_door_client, wire_door_settings
from .._interactions_store import await_add_event, configure_interactions_store, wire_ask_client, wire_ask_settings
from ..interactions._continuation_support import bind_no_identity
from ..routers.interactions._harness import make_request


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    # the interactions surface is OFF with no Redis. These tests exercise the ON
    # feature, so configure its store — the fake connection still stands in; only the
    # presence gate reads this env var.
    configure_interactions_store(monkeypatch)


class FakeChannel(DeliverOnlyChannel):
    """Records every delivery; the test then plays the human by POSTing
    a typed answer to the recorded ``callback_url``."""

    def __init__(self) -> None:
        self.deliveries: list[ChannelDelivery] = []

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.deliveries.append(delivery)
        return self.outcome(delivery, [])


class FailingChannel(DeliverOnlyChannel):
    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        raise ChannelDeliveryError("provider unreachable")


class BuggyChannel(DeliverOnlyChannel):
    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        raise RuntimeError("plugin bug")


class FormChannel(FakeChannel):
    """A channel that advertises the ``supports_form_delivery`` capability, so a
    ``form`` question is delivered to it (schema carried on the delivery)."""

    supports_form_delivery = True


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    wire_door_client(monkeypatch, fake_client_ctx)
    wire_door_settings(monkeypatch, settings)
    monkeypatch.setattr(callback_claim, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(callback_claim, "interactions_settings", lambda: settings)
    wire_ask_client(monkeypatch, fake_client_ctx)
    wire_ask_settings(monkeypatch, settings)
    # The detached continuation fire clears its durable due-record through the
    # continuation module's own client seam — point it at the same fake.
    monkeypatch.setattr(continuation_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_due, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(delivery_ladder_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_due, "interactions_settings", lambda: settings)
    monkeypatch.setattr(delivery_ladder_module, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)
    return SimpleNamespace(settings=settings, store=store, fake=fake_redis)


@pytest.fixture
def fake_channel(register_channel):
    """A ``FakeChannel`` registered as ``fake``."""
    return register_channel("fake", FakeChannel())


async def _await_delivery(channel: FakeChannel) -> ChannelDelivery:
    """Poll until ``deliver`` ran (it runs after the add event, inside the asking
    task) — fail the test on timeout, never hang."""
    assert await condition_holds_within_bound(lambda: bool(channel.deliveries)), "channel.deliver was never called"
    return channel.deliveries[0]


def _ticket(delivery: ChannelDelivery) -> str:
    return delivery.callback_url.rsplit("/", 1)[-1]


def _tune(monkeypatch, wired, **overrides) -> InteractionsSettings:
    """Re-point both seams at a copy of the wired settings carrying ``overrides``
    (the retry knobs, dialled down so a test never waits whole seconds)."""
    settings = wired.settings.model_copy(update=overrides)
    wire_door_settings(monkeypatch, settings)
    wire_ask_settings(monkeypatch, settings)
    return settings


def _empty(fake_redis) -> bool:
    # All five FakeRedis stores, ``_lists`` included (the reply channel is a list).
    return not (
        fake_redis._hashes or fake_redis._streams or fake_redis._zsets or fake_redis._strings or fake_redis._lists
    )


# -- the loop ------------------------------------------------------------------


async def test_fake_channel_text_loop(wired, fake_channel):
    # 1. an agent-side ask blocks, bound to the registered channel
    task = asyncio.create_task(ask("What is the magic word?", channel="fake", timeout=WAIT_TIMEOUT_S))
    iid, _gid = await await_add_event(wired.fake, wired.store)

    # 2. deliver() ran exactly once with the full delivery contract
    delivery = await _await_delivery(fake_channel)
    assert len(fake_channel.deliveries) == 1
    assert delivery.interaction_id == iid
    assert delivery.question == "What is the magic word?"
    assert delivery.answer_format == "text"
    assert delivery.options is None
    assert delivery.recipient is None  # no caller address -> the plugin's default
    assert delivery.callback_url.startswith("https://cb.example/api/interactions/callback/")

    # 3. the persisted request carries the channel; the add frame emits it
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.request.channel == "fake"
    assert pending_frame(state.request)["channel"] == "fake"

    # 4. play the human: POST the answer as {"answer": <value>}
    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "please"}')
    )
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"

    # 5. the blocked ask returns the TYPED answer (str) — loop closed
    assert await task == AskAnswer(answer="please", reply_to=None, params=None)


async def test_fake_channel_confirm_loop(wired, fake_channel):
    task = asyncio.create_task(ask("Deploy?", answer_format="confirm", channel="fake", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)
    assert delivery.answer_format == "confirm"

    # Tap flow: the GET-confirm page's form POSTs an empty body → recorded True.
    resp = await router.callback(make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b""))
    assert resp.status_code == 200
    answered = await task
    assert isinstance(answered, AskAnswer)
    assert answered.answer is True  # the TYPED bool
    assert answered == AskAnswer(answer=True, reply_to=None, params=None)


_PNG = base64.b64encode(bytes.fromhex("89504e470d0a1a0a")).decode()
_DATA_PNG = f"data:image/png;base64,{_PNG}"


async def test_data_media_forwarded_absolute_on_channel_delivery(wired, fake_channel):
    # A data: image on a channel ask is stored by reference and its served ref must be
    # ABSOLUTE on the ChannelDelivery — a vendor fetches it off-origin, and a relative
    # ``/api/interactions/media/{id}`` would be unfetchable. https/link items pass through.
    media: list[MediaItem | dict[str, Any]] = [
        {"kind": "image", "url": _DATA_PNG, "caption": "shot"},
        {"kind": "image", "url": "https://cdn.example/x.png"},
        {"kind": "link", "url": "https://docs.example/p"},
    ]
    task = asyncio.create_task(ask("See this?", channel="fake", media=media, timeout=WAIT_TIMEOUT_S))
    iid, _gid = await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)

    assert delivery.media is not None
    # The data: image is swapped for an ABSOLUTE served url under the public base url.
    assert delivery.media[0].url.startswith("https://cb.example" + MEDIA_ROUTE_PREFIX)
    assert delivery.media[0].caption == "shot"
    # https/link items ride through unchanged.
    assert delivery.media[1].url == "https://cdn.example/x.png"
    assert delivery.media[2].url == "https://docs.example/p"

    # The persisted record keeps the platform's own served reference of the SAME stored item.
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.request.media is not None
    assert "https://cb.example" + state.request.media[0].url == delivery.media[0].url

    # Close the loop so the blocked caller unwinds.
    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "yes"}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer="yes", reply_to=None, params=None)


async def test_data_media_channel_ask_requires_public_base_url(monkeypatch, wired, fake_channel):
    # With no public base url, a channel ask carrying a data: image must fail loudly at ask
    # time (the setting named), never emit a relative served ref onto a channel delivery —
    # mirroring the notify path's data:-image refusal.
    set_public_base_url(monkeypatch, None)
    media: list[MediaItem | dict[str, Any]] = [{"kind": "image", "url": _DATA_PNG}]
    with pytest.raises(RuntimeError, match="TAI_PUBLIC_BASE_URL"):
        await ask("See this?", channel="fake", media=media, timeout=5)
    # No delivery ever ran and nothing was persisted (the raise is before any store).
    assert fake_channel.deliveries == []
    assert not wired.fake._hashes


async def test_add_frame_omits_channel_when_unset(wired):
    # No channel → the add frame has NO ``channel`` key (conditional, like
    # ``server_verified``) and the persisted request carries None.
    task = asyncio.create_task(ask("q", timeout=WAIT_TIMEOUT_S))
    iid, _gid = await await_add_event(wired.fake, wired.store)
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.request.channel is None
    assert "channel" not in pending_frame(state.request)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_delivery_runs_after_persist(wired, register_channel):
    # The callback ticket must be claimable at deliver time: the persisted state
    # already exists when the channel is handed the delivery.
    seen: dict = {}

    class ProbingChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            seen["state"] = await wired.store.get_state(wired.fake, delivery.interaction_id)
            seen["delivery"] = delivery
            return self.outcome(delivery, [])

    register_channel("probe", ProbingChannel())
    task = asyncio.create_task(ask("q", channel="probe", timeout=WAIT_TIMEOUT_S))
    _iid, _gid = await await_add_event(wired.fake, wired.store)
    await poll_until(lambda: "delivery" in seen)

    assert seen["state"] is not None  # persisted BEFORE deliver
    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(seen["delivery"])}, body=b'{"answer": "done"}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer="done", reply_to=None, params=None)


async def test_channel_external_url_is_callback_url(wired, fake_channel):
    # For a channel-delivered external ask, the stored tappable url IS the
    # callback door — no link builder involved.
    task = asyncio.create_task(ask("Approve?", answer_format="external", channel="fake", timeout=WAIT_TIMEOUT_S))
    iid, _gid = await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)

    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.request.format_payload is not None
    assert state.request.format_payload["url"] == delivery.callback_url

    # EXTERNAL keeps the verbatim-dict semantics — no {"answer": ...} envelope.
    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"approved": true}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer={"approved": True}, reply_to=None, params=None)


async def test_recipient_forwarded_in_delivery(wired, fake_channel):
    # The caller-requested address rides the delivery verbatim; the skeleton
    # resolves nothing — allowlist validation is the plugin's job.
    task = asyncio.create_task(ask("Ping?", channel="fake", recipient="123456", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)

    assert delivery.recipient == "123456"

    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "pong"}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer="pong", reply_to=None, params=None)


async def test_recipient_persisted_on_record(wired, fake_channel):
    # The caller-requested address is also recorded on the durable question (feed
    # attribution), not only forwarded to the channel delivery.
    task = asyncio.create_task(ask("Ping?", channel="fake", recipient="123456", timeout=WAIT_TIMEOUT_S))
    iid, _gid = await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)

    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.request.recipient == "123456"

    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "pong"}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer="pong", reply_to=None, params=None)


async def test_channel_delivery_forwards_media_and_inbox_keeps_it(wired, fake_channel):
    # Full parity: display media is FORWARDED to the channel — the
    # ChannelDelivery carries the SAME stored items the inbox add frame renders. A channel
    # that renders only text ignores ``delivery.media``; one that renders it shows it.
    media: list[MediaItem | dict[str, Any]] = [
        {"kind": "image", "url": "https://cdn.example/p.png", "caption": "A product"}
    ]
    task = asyncio.create_task(ask("Which?", channel="fake", media=media, timeout=WAIT_TIMEOUT_S))
    iid, _gid = await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)

    # An https image passes through substitution unchanged, so the delivery carries it.
    assert delivery.media is not None
    assert delivery.media[0].url == "https://cdn.example/p.png"
    assert delivery.media[0].caption == "A product"

    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert pending_frame(state.request)["media"] == media

    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "ok"}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer="ok", reply_to=None, params=None)


async def test_channel_select_delivery_carries_options(wired, fake_channel):
    task = asyncio.create_task(
        ask("Pick one", answer_format="select", options=["red", "blue"], channel="fake", timeout=WAIT_TIMEOUT_S)
    )
    await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)

    assert delivery.answer_format == "select"
    assert delivery.options == ["red", "blue"]

    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "blue"}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer="blue", reply_to=None, params=None)  # the TYPED chosen option, not a dict


# -- loud validation (nothing persisted) ----------------------------------------


@pytest.mark.usefixtures("register_channel")
async def test_unknown_channel_rejected_up_front(wired):
    with pytest.raises(ValueError, match="unknown channel"):
        await ask("q", channel="nope", timeout=5)
    assert _empty(wired.fake)  # rejected BEFORE any state was written


async def test_channel_forbids_link_non_external(wired, fake_channel):
    with pytest.raises(ValueError, match="link is forbidden when a channel is set"):
        await ask("q", channel="fake", link="{callback_url}", timeout=5)
    assert _empty(wired.fake)


async def test_channel_forbids_link_external(wired, fake_channel):
    with pytest.raises(ValueError, match="link is forbidden when a channel is set"):
        await ask("q", answer_format="external", channel="fake", link="{callback_url}", timeout=5)
    assert _empty(wired.fake)


async def test_channel_forbids_verifier(wired, fake_channel):
    with pytest.raises(ValueError, match=r"verifier is forbidden .* \(a channel's reply carries no signature\)"):
        await ask(
            "q", answer_format="external", channel="fake", verifier=TopicVerifierBinding(verifier="github"), timeout=5
        )
    assert _empty(wired.fake)


async def test_channel_without_form_capability_rejects_form(wired, fake_channel):
    # FakeChannel does not advertise ``supports_form_delivery``: a form is refused
    # loudly, naming the channel — nothing persisted.
    with pytest.raises(ValueError, match="channel 'fake' does not deliver form questions"):
        await ask("q", answer_format="form", schema={"type": "object", "properties": {}}, channel="fake", timeout=5)
    assert _empty(wired.fake)


async def test_form_channel_without_schema_raises_before_persist(wired, register_channel):
    # An advertising channel still requires a schema for a form; the missing-schema
    # guard fires in ``_build_payload`` BEFORE any state is written.
    register_channel("form", FormChannel())
    with pytest.raises(ValueError, match="answer_format 'form' requires a schema"):
        await ask("q", answer_format="form", channel="form", timeout=5)
    assert _empty(wired.fake)


_TIMED_RANGE = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date"},
        "start_time": {"type": "string", "format": "time", "timeOf": "start"},
        "end": {"type": "string", "format": "date", "rangeStart": "start"},
        "end_time": {"type": "string", "format": "time", "timeOf": "end"},
    },
}


@pytest.mark.parametrize(
    ("schema", "pages", "message"),
    [
        (
            {
                "type": "object",
                "properties": {**_TIMED_RANGE["properties"], "note": {"type": "string", "timeOf": "end"}},
            },
            None,
            "form schema property 'note' carries timeOf but is not a time property",
        ),
        (
            _TIMED_RANGE,
            [
                {
                    "title": "Dates",
                    "elements": [
                        {"kind": "field", "name": "start"},
                        {"kind": "field", "name": "start_time"},
                        {"kind": "field", "name": "end"},
                    ],
                },
                {"title": "Late", "elements": [{"kind": "field", "name": "end_time"}]},
            ],
            "form schema property 'end_time' is the time of 'end' and must sit on the same page",
        ),
    ],
)
async def test_form_channel_refuses_a_broken_time_of_before_persist(wired, schema, pages, message, register_channel):
    # A ``timeOf`` time that is not a time field, or that sits on another page than its date, is
    # refused when the form is asked over a channel, naming the property, before any state is written.
    register_channel("form", FormChannel())
    with pytest.raises(ValueError, match=re.escape(message)):
        await ask("q", answer_format="form", schema=schema, pages=pages, channel="form", timeout=5)
    assert _empty(wired.fake)


async def test_form_channel_delivery_carries_schema_and_loops(wired, register_channel):
    # A form over a channel that advertises the capability: the delivery carries the
    # normalized schema, and the human's typed dict answer round-trips through the
    # callback door back to the blocked caller.
    schema = {"type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}}}
    channel = FormChannel()
    register_channel("form", channel)
    task = asyncio.create_task(
        ask("Fill this in", answer_format="form", schema=schema, channel="form", timeout=WAIT_TIMEOUT_S)
    )
    iid, _gid = await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(channel)
    assert delivery.answer_format == "form"
    assert delivery.schema == schema

    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.request.format_payload == {"schema": schema}

    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": {"x": 7}}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer={"x": 7}, reply_to=None, params=None)


class _OptForm(BaseModel):
    # A nullable pydantic field -> ``anyOf`` (no scalar ``type``): outside the
    # channel-deliverable subset, so its JSON schema must be refused at ask time.
    name: str | None = None


@pytest.mark.parametrize(
    ("schema", "match"),
    [
        (_OptForm, "property 'name' has type None"),
        ({"type": "object", "properties": {"tags": {"type": "array"}}}, "array but declares no object 'items'"),
        (
            {"type": "object", "properties": {"nums": {"type": "array", "items": {"type": "integer"}}}},
            "array whose items are not strings",
        ),
        (
            {"type": "object", "properties": {"n": {"type": "integer", "enum": [1, 2]}}},
            "property 'n' has an enum but is not a 'string'",
        ),
        ({"type": "object", "properties": {}}, "non-empty object 'properties'"),
        (
            {"type": "object", "required": ["ghost"], "properties": {"x": {"type": "string"}}},
            "'required' names undeclared properties",
        ),
    ],
)
async def test_channel_form_bad_schema_refused_before_persist(wired, schema, match, register_channel):
    # A channel form whose schema is outside the renderable subset is refused
    # loudly at ask time — BEFORE any state is written (never a persisted question
    # whose callback form page would 500 on the human).
    register_channel("form", FormChannel())
    with pytest.raises(ValueError, match=match):
        await ask("q", answer_format="form", schema=schema, channel="form", timeout=5)
    assert _empty(wired.fake)


class NoHookFormChannel(DeliverOnlyChannel):
    """A form channel with a channel-SPECIFIC schema limit — the property name ``reserved`` is
    unrenderable on this medium — and no ask-time hook. The generic subset accepts it (a scalar
    string), so only the delivery path refuses it (``ChannelInputError``): a bad schema passes
    ask-time, persists, and fails only at delivery — the class of bug the hook closes."""

    supports_form_delivery = True

    def __init__(self) -> None:
        self.deliveries: list[ChannelDelivery] = []

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.deliveries.append(delivery)
        if "reserved" in ((delivery.schema or {}).get("properties") or {}):
            raise ChannelInputError("form property 'reserved': reserved on this channel")
        return self.outcome(delivery, [])


class HookFormChannel(NoHookFormChannel):
    """The same medium WITH the ask-time ``validate_form_schema`` hook: it refuses ``reserved``
    (``ValueError``) exactly as the delivery path would."""

    def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
        if "reserved" in (schema.get("properties") or {}):
            raise ValueError("form property 'reserved': reserved on this channel")


_RESERVED_SCHEMA = {"type": "object", "properties": {"reserved": {"type": "string"}}}


async def test_validate_form_schema_hook_refuses_at_ask_time_before_persist(wired, register_channel):
    # WITH the hook: the channel-specific limit is enforced at the chokepoint,
    # BEFORE any state is written — a ValueError naming the property, deliver never
    # reached, nothing persisted.
    channel = HookFormChannel()
    register_channel("capform", channel)
    with pytest.raises(ValueError, match="'reserved'"):
        await ask("q", answer_format="form", schema=_RESERVED_SCHEMA, channel="capform", timeout=5)
    assert _empty(wired.fake)  # nothing persisted
    assert channel.deliveries == []  # delivery was never attempted


async def test_without_the_hook_the_bad_schema_persists_then_fails_at_delivery(wired, register_channel):
    # The red baseline the hook fixes: a channel with NO ask-time hook passes the
    # generic subset check, PERSISTS the question, and only fails when delivery
    # refuses the reserved property — after which the state is pruned.
    channel = NoHookFormChannel()
    register_channel("nohookform", channel)
    with pytest.raises(ChannelInputError, match="'reserved'"):
        await ask("q", answer_format="form", schema=_RESERVED_SCHEMA, channel="nohookform", timeout=5)
    assert channel.deliveries != []  # it reached delivery (persisted first)
    assert await wired.store.count_open(wired.fake) == 0  # pruned on the delivery failure


async def test_recipient_without_channel_rejected(wired):
    # An address is meaningless without a channel to send on.
    with pytest.raises(ValueError, match="recipient requires a channel"):
        await ask("q", recipient="123456", timeout=5)
    assert _empty(wired.fake)


@pytest.mark.parametrize("bad_recipient", ["", "   "])
async def test_blank_recipient_with_channel_rejected(wired, fake_channel, bad_recipient):
    # Rejected up-front as a clean ValueError — never a post-persist pydantic
    # error from the delivery frame's recipient validator.
    with pytest.raises(ValueError, match="recipient must be a non-empty address"):
        await ask("q", channel="fake", recipient=bad_recipient, timeout=5)
    assert _empty(wired.fake)


async def test_channel_rejects_options_on_confirm(wired, fake_channel):
    # Rejected up-front as a clean ValueError — confirm carries no options (only select's
    # required answer set and text's suggested replies do).
    with pytest.raises(ValueError, match="options are not valid with answer_format 'confirm'"):
        await ask("q", answer_format="confirm", channel="fake", options=["a", "b"], timeout=5)
    assert _empty(wired.fake)


async def test_channel_text_delivery_carries_suggested_reply_options(wired, fake_channel):
    # TEXT suggested replies ride the channel delivery; a tapped option submits its OWN text
    # as the free-text answer (which validates as any string).
    task = asyncio.create_task(ask("How's it going?", channel="fake", options=["Good", "Bad"], timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    delivery = await _await_delivery(fake_channel)

    assert delivery.answer_format == "text"
    assert delivery.options == ["Good", "Bad"]

    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "Good"}')
    )
    assert resp.status_code == 200
    assert await task == AskAnswer(answer="Good", reply_to=None, params=None)


async def test_channel_requires_public_base_url(monkeypatch, fake_redis, fake_client_ctx, fake_channel):
    set_public_base_url(monkeypatch, None)
    settings = InteractionsSettings()
    wire_ask_client(monkeypatch, fake_client_ctx)
    wire_ask_settings(monkeypatch, settings)
    with pytest.raises(RuntimeError, match="TAI_PUBLIC_BASE_URL"):
        await ask("q", channel="fake", timeout=5)


# -- failed delivery: prune + raise, never a silent zombie question -------------


async def test_delivery_failure_prunes_and_raises(wired, register_channel):
    register_channel("boom", FailingChannel())
    with pytest.raises(ChannelDeliveryError, match="provider unreachable"):
        await ask("q", channel="boom", timeout=5)

    # The persisted question was pruned: nothing open, nothing claimable.
    assert await wired.store.count_open(wired.fake) == 0


async def test_delivery_bug_prunes_and_raises(wired, register_channel):
    register_channel("buggy", BuggyChannel())
    with pytest.raises(RuntimeError, match="plugin bug"):
        await ask("q", channel="buggy", timeout=5)

    assert await wired.store.count_open(wired.fake) == 0


# -- delivery_failed platform event on terminal abandonment ---------------------


async def test_terminal_delivery_failure_emits_delivery_failed_once(wired, monkeypatch, register_channel):
    # A send that fails for good (question pruned, nothing answered) STATES the fact as
    # exactly one ``interactions_delivery_failed`` event carrying the channel, the
    # interaction id, the recipient, and the error text — and the original delivery
    # error still propagates unchanged (the event rides alongside, never replaces it).
    from tai42_skeleton.hooks import manager_reach

    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    captured: dict[str, str] = {}

    class CapturingFailer(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            captured["iid"] = delivery.interaction_id
            raise ChannelDeliveryError("provider unreachable")

    register_channel("boom", CapturingFailer())
    with pytest.raises(ChannelDeliveryError, match="provider unreachable"):
        await ask("q", channel="boom", recipient="@ops", timeout=5)

    assert len(hooks.events) == 1
    event = hooks.events[0]
    assert event.topic == DELIVERY_FAILED_EVENT_TOPIC == "interactions_delivery_failed"
    assert event.payload == {
        "channel": "boom",
        "interaction_id": captured["iid"],
        "recipient": "@ops",
        "error": "provider unreachable",
    }
    # The question was still pruned — the event does not change the terminal cleanup.
    assert await wired.store.count_open(wired.fake) == 0


async def test_delivery_success_after_retry_emits_no_delivery_failed(wired, monkeypatch, register_channel):
    # A transient failure that RECOVERS on the retry (the second attempt delivers and
    # the answer lands) is not a terminal abandonment: no ``delivery_failed`` event.
    from tai42_skeleton.hooks import manager_reach

    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    _tune(monkeypatch, wired, delivery_retry_backoff_seconds=0.01)
    attempts: list[ChannelDelivery] = []

    class FlakyChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            attempts.append(delivery)
            if len(attempts) == 1:
                raise ChannelDeliveryError("provider throttled", retryable=True)
            resp = await router.callback(
                make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "second"}')
            )
            assert resp.status_code == 200
            return self.outcome(delivery, [])

    register_channel("flaky", FlakyChannel())
    assert await ask("q", channel="flaky", timeout=WAIT_TIMEOUT_S) == AskAnswer(
        answer="second", reply_to=None, params=None
    )

    assert len(attempts) == 2
    assert hooks.events == []  # the recovered delivery never states a terminal failure


async def test_cancelled_delivery_emits_no_delivery_failed(wired, monkeypatch, register_channel):
    # Cancellation is not a delivery failure — the caller went away — so the terminal
    # path propagates the CancelledError WITHOUT stating a ``delivery_failed`` event.
    from tai42_skeleton.hooks import manager_reach

    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)

    class CancelledChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            raise asyncio.CancelledError

    register_channel("cancelled", CancelledChannel())
    with pytest.raises(asyncio.CancelledError):
        await ask("q", channel="cancelled", timeout=5)

    assert hooks.events == []


async def test_failed_delivery_ticket_unclaimable(wired, register_channel):
    # After the prune, the minted ticket resolves to a dead interaction: the
    # callback door answers the uniform 404 — no late answer can resurrect it.
    captured: dict = {}

    class CapturingFailer(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            captured["delivery"] = delivery
            raise ChannelDeliveryError("send failed")

    register_channel("capfail", CapturingFailer())
    with pytest.raises(ChannelDeliveryError):
        await ask("q", channel="capfail", timeout=5)

    resp = await router.callback(
        make_request("POST", path_params={"ticket": _ticket(captured["delivery"])}, body=b'{"answer": "late"}')
    )
    assert resp.status_code == 404


async def test_delivery_failure_after_recorded_answer_falls_through(wired, monkeypatch, register_channel):
    # A fast reply can land before the delivery failure surfaces (e.g. the
    # provider accepted the message, the human answered, and only then the send
    # call errored). ``prune_pending`` then reports already-answered — the
    # recorded answer is returned, never discarded, and nothing raises. And the
    # answered/gone fall-through emits NO delivery_failed event: the human WAS
    # reached, so there is no participant-impacting failure fact to state.
    from tai42_skeleton.hooks import manager_reach

    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)

    class AnswerThenFail(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            resp = await router.callback(
                make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "fast"}')
            )
            assert resp.status_code == 200
            raise ChannelDeliveryError("send failed after the reply landed")

    register_channel("racy", AnswerThenFail())
    assert await ask("q", channel="racy", timeout=WAIT_TIMEOUT_S) == AskAnswer(
        answer="fast", reply_to=None, params=None
    )

    assert hooks.events == []


@in_virtual_time
async def test_hung_delivery_times_out_prunes_and_raises(wired, register_channel):
    # ``deliver`` is one sub-second send attempt bounded by the ask's whole
    # timeout budget; a deliver still running at that deadline is a hung plugin,
    # so the ask fails loudly instead of blocking forever on the send.
    budget_s = 60.0

    class HungChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            await asyncio.sleep(2 * budget_s)
            return self.outcome(delivery, [])

    register_channel("hung", HungChannel())
    with pytest.raises(ChannelDeliveryError, match=r"delivery timed out after .*interaction"):
        await ask("q", channel="hung", timeout=budget_s)

    # The persisted question was pruned: nothing open, nothing claimable.
    assert await wired.store.count_open(wired.fake) == 0


async def test_retryable_failure_retries_and_the_second_attempt_delivers(wired, monkeypatch, register_channel):
    # A transient failure is re-attempted inside the ask's budget; the question
    # stays open between attempts (never pruned), so the retry's delivery still
    # carries a claimable ticket and the loop closes normally.
    _tune(monkeypatch, wired, delivery_retry_backoff_seconds=0.01)
    attempts: list[Any] = []

    class FlakyChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            attempts.append(delivery)
            if len(attempts) == 1:
                raise ChannelDeliveryError("provider throttled", retryable=True)
            # Still persisted: the intermediate failure pruned nothing.
            assert await wired.store.get_state(wired.fake, delivery.interaction_id) is not None
            resp = await router.callback(
                make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "second"}')
            )
            assert resp.status_code == 200
            return self.outcome(delivery, [])

    register_channel("flaky", FlakyChannel())
    assert await ask("q", channel="flaky", timeout=WAIT_TIMEOUT_S) == AskAnswer(
        answer="second", reply_to=None, params=None
    )

    assert len(attempts) == 2
    assert attempts[0].interaction_id == attempts[1].interaction_id  # the same question, re-sent


async def test_non_retryable_failure_is_not_retried(wired, monkeypatch, register_channel):
    # The default classification: one attempt, then prune + raise. An unknown
    # fault is never blind-retried.
    _tune(monkeypatch, wired, delivery_retry_backoff_seconds=0.01)
    attempts: list[ChannelDelivery] = []

    class HardFailer(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            attempts.append(delivery)
            raise ChannelDeliveryError("recipient refused")

    register_channel("hard", HardFailer())
    with pytest.raises(ChannelDeliveryError, match="recipient refused"):
        await ask("q", channel="hard", timeout=5)

    assert len(attempts) == 1
    assert await wired.store.count_open(wired.fake) == 0


async def test_retries_exhaust_the_attempt_cap_then_prune_and_raise(wired, monkeypatch, register_channel):
    # ``delivery_max_attempts`` is the total attempt count; the LAST error is the
    # one that surfaces, and only then is the question pruned.
    _tune(monkeypatch, wired, delivery_max_attempts=2, delivery_retry_backoff_seconds=0.01)
    attempts: list[ChannelDelivery] = []

    class AlwaysThrottled(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            attempts.append(delivery)
            raise ChannelDeliveryError(f"throttled #{len(attempts)}", retryable=True)

    register_channel("throttled", AlwaysThrottled())
    with pytest.raises(ChannelDeliveryError, match="throttled #2"):
        await ask("q", channel="throttled", timeout=5)

    assert len(attempts) == 2
    assert await wired.store.count_open(wired.fake) == 0


async def test_retry_after_wins_over_the_backoff(wired, monkeypatch, register_channel):
    # The medium asked for longer than the computed backoff — its wait is honored.
    _tune(monkeypatch, wired, delivery_max_attempts=2, delivery_retry_backoff_seconds=0.001)
    asked_for = 0.08
    at: list[float] = []

    class RetryAfterChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            at.append(asyncio.get_running_loop().time())
            raise ChannelDeliveryError("slow down", retryable=True, retry_after=asked_for)

    register_channel("slowdown", RetryAfterChannel())
    with pytest.raises(ChannelDeliveryError, match="slow down"):
        await ask("q", channel="slowdown", timeout=5)

    assert len(at) == 2
    assert at[1] - at[0] >= asked_for  # the retry_after wait, not the 1ms backoff


async def test_no_retry_once_the_budget_cannot_hold_the_wait(wired, monkeypatch, register_channel):
    # Attempts remain, but the ask's budget cannot hold the backoff wait: no
    # further attempt is made — prune + raise the failure at hand.
    _tune(monkeypatch, wired, delivery_max_attempts=5, delivery_retry_backoff_seconds=10)
    attempts: list[ChannelDelivery] = []

    class AlwaysThrottled(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            attempts.append(delivery)
            raise ChannelDeliveryError("throttled", retryable=True)

    register_channel("nobudget", AlwaysThrottled())
    with pytest.raises(ChannelDeliveryError, match="throttled"):
        await ask("q", channel="nobudget", timeout=0.2)

    assert len(attempts) == 1
    assert await wired.store.count_open(wired.fake) == 0


async def test_cancelled_delivery_is_never_retried(wired, monkeypatch, register_channel):
    # Cancellation is not a transient send failure: no retry, prune, propagate.
    _tune(monkeypatch, wired, delivery_max_attempts=3, delivery_retry_backoff_seconds=0.01)
    attempts: list[ChannelDelivery] = []

    class CancelledChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            attempts.append(delivery)
            raise asyncio.CancelledError

    register_channel("cancelled", CancelledChannel())
    with pytest.raises(asyncio.CancelledError):
        await ask("q", channel="cancelled", timeout=5)

    assert len(attempts) == 1
    assert await wired.store.count_open(wired.fake) == 0


async def test_hung_delivery_that_recorded_an_answer_in_time_returns_it(wired, register_channel):
    # The reply lands while deliver is still hanging, then the hang consumes the rest of the
    # ONE ask budget: the answer was given in time, so the ask returns it.
    class AnswerThenHang(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            resp = await router.callback(
                make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "fast"}')
            )
            assert resp.status_code == 200
            await asyncio.sleep(60)
            return self.outcome(delivery, [])

    register_channel("hang", AnswerThenHang())
    assert await ask("q", channel="hang", timeout=0.3) == AskAnswer(answer="fast", reply_to=None, params=None)


async def test_an_answer_taken_after_the_deadline_is_returned_by_a_last_read_still_open(
    wired, monkeypatch, fake_channel
):
    # The door takes an answer until the question is removed, which the asker does after its last read.
    read = InteractionStore.wait_for_reply

    async def answered_late(self, *args, **kwargs):
        delivery = fake_channel.deliveries[0]
        assert await condition_holds_within_bound(lambda: datetime.now(UTC) > delivery.timeout_at)
        resp = await router.callback(
            make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "late"}')
        )
        assert response_data(resp)["status"] == "answered"
        return await read(self, *args, **kwargs)

    monkeypatch.setattr(InteractionStore, "wait_for_reply", answered_late)

    assert await ask("q", channel="fake", timeout=0.1) == AskAnswer(answer="late", reply_to=None, params=None)


# -- one budget for the whole ask: delivery time shrinks the answer wait --------


async def test_delivery_time_shrinks_the_answer_wait(wired, monkeypatch, register_channel):
    # ONE deadline bounds the whole ask — delivery attempts, their backoff, AND the
    # answer wait together — so a delivery phase that consumed measurable time leaves
    # the reply wait strictly LESS than the full budget.
    original = InteractionStore.wait_for_reply
    captured: dict[str, float] = {}

    async def capturing(self, r, reply_to, timeout_seconds, grace_seconds):
        captured["timeout"] = timeout_seconds
        return await original(self, r, reply_to, timeout_seconds, grace_seconds)

    monkeypatch.setattr(InteractionStore, "wait_for_reply", capturing)
    delivery_cost = 0.1

    class SlowDeliverChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            await asyncio.sleep(delivery_cost)  # measurable delivery time
            resp = await router.callback(
                make_request("POST", path_params={"ticket": _ticket(delivery)}, body=b'{"answer": "ok"}')
            )
            assert resp.status_code == 200
            return self.outcome(delivery, [])

    register_channel("slowdeliver", SlowDeliverChannel())
    assert await ask("q", channel="slowdeliver", timeout=5) == AskAnswer(answer="ok", reply_to=None, params=None)

    assert captured["timeout"] < 5  # not the full budget
    assert captured["timeout"] <= 5 - delivery_cost  # the delivery time was subtracted


async def test_delivery_that_eats_the_budget_times_out_without_a_forever_wait(wired, monkeypatch, register_channel):
    # A delivery that consumes effectively the whole budget leaves only a shrunken
    # answer wait: the ask times out, the question is pruned, and the reply wait is
    # never handed a non-positive timeout (which redis BLPOP would read as
    # block-forever). The delivery's time is the test's: it moves the loop clock the
    # deadline is read on, so the attempt returns inside its bound on any host.
    budget = 30.0
    left_after_delivery = 0.5
    original = InteractionStore.wait_for_reply
    timeouts: list[float] = []

    async def capturing(self, r, reply_to, timeout_seconds, grace_seconds):
        timeouts.append(timeout_seconds)
        return await original(self, r, reply_to, timeout_seconds, grace_seconds)

    monkeypatch.setattr(InteractionStore, "wait_for_reply", capturing)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    consumed = [0.0]
    monkeypatch.setattr(loop, "time", lambda: real_time() + consumed[0])

    class BudgetEatingChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            # Returns successfully with all but ``left_after_delivery`` of the budget
            # gone; no answer is posted, so the shrunken wait finds nothing.
            consumed[0] += budget - left_after_delivery
            return self.outcome(delivery, [])

    register_channel("budgeteater", BudgetEatingChannel())
    with pytest.raises(InteractionTimeoutError, match="with no answer"):
        await ask("q", channel="budgeteater", timeout=budget)

    assert await wired.store.count_open(wired.fake) == 0  # pruned
    # BLPOP is never asked to block forever: the wait is handed the shrunken remainder —
    # never a non-positive value, never more than the delivery left.
    assert timeouts
    assert all(0 < t <= left_after_delivery for t in timeouts)


async def test_timeout_when_record_already_gone_reports_gone(wired, monkeypatch, register_channel):
    # TOCTOU at the timeout prune: the question record has already vanished
    # (expired, or the pending-list reconciler pruned a deadline-crossed question)
    # before the timeout prune runs, so the prune reports "gone". The timeout
    # message must name that state — never claim a late answer was recorded.
    async def gone(self, r, interaction_id, group_id):
        return "gone"

    monkeypatch.setattr(InteractionStore, "prune_pending", gone)

    class SilentChannel(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            return self.outcome(delivery, [])  # delivered, but no answer is ever posted

    register_channel("silent", SilentChannel())
    with pytest.raises(InteractionTimeoutError, match="already gone"):
        await ask("q", channel="silent", timeout=0.05)


# -- async-park callback-door parity ------------------------------------------


@pytest.mark.usefixtures("parkable_tool_call")
async def test_async_park_callback_door_answerable_through_the_retention_horizon(monkeypatch, wired, fake_channel):
    # Door parity for an async park: the channel-delivery callback ticket carries the
    # SAME retention horizon (``idle_ttl_seconds``) past the deadline the state hash
    # does, so the public callback route and the authenticated /answer route stay
    # answerable through the identical (expiry_at, expiry_at + idle_ttl) window — never
    # one door rejecting a late answer the other still accepts. With idle_ttl = 90s the
    # window closes at expiry_at + 90. The continuation is stubbed — this exercises the
    # door, not the resume.
    _tune(monkeypatch, wired, idle_ttl_seconds=90)
    resumed: list[Any] = []

    async def _stub(
        tool,
        interaction_id,
        answer,
        park_asked_by=(),
        *,
        answered_by,
        reply_to_medium_message_id,
        params,
    ):
        resumed.append(answer)
        return SuspendedInteraction(interaction_id=interaction_id)

    monkeypatch.setattr(continuation_module, "_run_continuation", _stub)
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)

    expiry = datetime.now(UTC) + timedelta(seconds=200)
    result = await ask("Approve?", channel="fake", mode="async", expiry_at=expiry)
    assert isinstance(result, SuspendedInteraction)
    ticket = _ticket(fake_channel.deliveries[0])

    # Into the window: PAST expiry_at (200s) but WITHIN the horizon (expiry_at + 90 =
    # 290s). Without the horizon on the ticket, ``resolve_ticket`` would now return None
    # and the callback door would 404 — while the state hash, and therefore the
    # authenticated door, is still live.
    wired.fake.advance(245)
    assert await wired.store.get_state(wired.fake, result.interaction_id) is not None

    resp = await router.callback(make_request("POST", path_params={"ticket": ticket}, body=b'{"answer": "yes"}'))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"
    # The claim fired the stored continuation once, on its detached task.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert resumed == ["yes"]
