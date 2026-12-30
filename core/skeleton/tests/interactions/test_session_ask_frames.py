"""A session's ask always reaches its channel: rendered where the channel can, else a link to its question card."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, ChannelDeliveryError, ChannelInputError, SendOutcome
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import app
from tai42_skeleton.interactions.ask import delivery as delivery_module
from tai42_skeleton.interactions.ask.delivery import DeliveryFrames, deliver_with_retry
from tai42_skeleton.interactions.ask.session_frames import link_frame, question_card_url, session_ask_frames
from tai42_skeleton.interactions.ask.validate import validate_ask_arguments
from tai42_skeleton.interactions.store import InteractionStore

from .._ask_delivery import delivery_window
from .._deployment_settings import set_public_base_url
from .._fakes.addressing_channels import AddressingChannel
from .._interactions_store import pending_question_store

_FLAT = {"type": "object", "properties": {"name": {"type": "string"}}}
_NESTED = {"type": "object", "properties": {"inner": {"type": "object", "properties": {"x": {"type": "string"}}}}}
_CARD = "https://deploy.example/sessions/s-1"
_CHOICES = {"options": {"name": [{"value": "Acme"}, {"value": "Globex"}]}}


class _Channel(AddressingChannel):
    """A neutral channel that records each frame and fails each send with ``failures`` in turn."""

    supports_form_delivery = False
    supports_form_reaction = False

    def __init__(self, failures: list[BaseException] | None = None) -> None:
        self.delivered: list[ChannelDelivery] = []
        self._failures = list(failures or [])

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.delivered.append(delivery)
        if self._failures:
            raise self._failures.pop(0)
        return self.outcome(delivery, [])

    async def notify(self, notification: Any) -> SendOutcome:  # pragma: no cover - not reached
        return self.outcome(notification, [])


class _FormChannel(_Channel):
    supports_form_delivery = True


class _ReactingFormChannel(_FormChannel):
    supports_form_reaction = True


class _LimitedFormChannel(_FormChannel):
    """A form channel whose own limit refuses every schema."""

    def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
        raise ValueError("this medium draws no more than zero fields")


class _ListReadingFormChannel(_FormChannel):
    """A form channel that draws the field ``name`` only where its choices come with the send."""

    def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
        if "name" not in option_fields:
            raise ValueError("name has no choices")


def _form_frame(
    schema: dict[str, Any] = _FLAT, *, reactions: dict[str, Any] | None = None, data: dict[str, Any] | None = None
) -> ChannelDelivery:
    return ChannelDelivery.model_validate(
        {
            "interaction_id": "i-1",
            "recipient": "r-1",
            "question": "Fill this in",
            "answer_format": "form",
            "schema": schema,
            "reactions": reactions,
            "data": data,
            "callback_url": "https://deploy.example/api/interactions/callback/tk",
            "timeout_at": datetime.now(UTC) + timedelta(minutes=5),
            "sensitive": False,
        }
    )


def _text_frame() -> ChannelDelivery:
    return ChannelDelivery(
        interaction_id="i-1",
        question="Proceed?",
        answer_format="text",
        callback_url="https://deploy.example/api/interactions/callback/tk",
        timeout_at=datetime.now(UTC) + timedelta(minutes=5),
        sensitive=False,
    )


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    set_public_base_url(monkeypatch, "https://deploy.example")
    reset_all_settings()
    yield
    reset_all_settings()


# -- the question card's address -------------------------------------------


@pytest.mark.usefixtures("deployed")
def test_the_question_card_is_the_session_s_page_under_the_public_address() -> None:
    assert question_card_url("s-1") == _CARD


@pytest.mark.usefixtures("deployed")
def test_the_sessions_page_path_is_a_setting_and_the_session_id_is_quoted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTED_UI_SESSIONS_PATH", "/app/sessions/")
    reset_all_settings()
    assert question_card_url("s 1/x") == "https://deploy.example/app/sessions/s%201%2Fx"


def test_a_question_card_with_no_public_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, None)
    with pytest.raises(RuntimeError, match="TAI_PUBLIC_BASE_URL is unset"):
        question_card_url("s-1")


def test_the_link_frame_carries_the_ask_s_text_and_the_card_where_the_answer_link_goes() -> None:
    link = link_frame(_form_frame(reactions={"field_changed": ["name"]}), _CARD)
    assert (link.answer_format, link.callback_url, link.question) == ("external", _CARD, "Fill this in")
    assert (link.schema, link.data, link.pages, link.reactions, link.wording) == (None, None, None, None, None)
    assert (link.interaction_id, link.recipient) == ("i-1", "r-1")


def test_the_link_frame_names_the_time_zone_the_ask_s_frame_carries() -> None:
    frame = _form_frame().model_copy(update={"time_zone": "Asia/Jerusalem"})
    assert link_frame(frame, _CARD).time_zone == "Asia/Jerusalem"


def test_the_link_frame_goes_from_the_sending_identity_the_ask_s_frame_carries() -> None:
    frame = _form_frame().model_copy(update={"sender_identity": "line-2"})
    assert link_frame(frame, _CARD).sender_identity == "line-2"


# -- the frame the channel takes -------------------------------------------


@pytest.mark.usefixtures("deployed")
def test_a_session_s_ask_that_is_no_form_is_its_one_frame() -> None:
    frame = _text_frame()
    assert session_ask_frames("c", _Channel(), frame, "s-1") == DeliveryFrames(first=frame, fallback=None)


@pytest.mark.usefixtures("deployed")
def test_a_free_ask_goes_as_a_text_ask() -> None:
    text = _text_frame()
    frame = text.model_copy(update={"answer_format": "free"})
    assert session_ask_frames("c", _Channel(), frame, "s-1") == DeliveryFrames(first=text, fallback=None)


@pytest.mark.usefixtures("deployed")
def test_the_channel_s_form_check_reads_the_fields_whose_choices_come_with_the_send() -> None:
    listed = _form_frame(data=_CHOICES)
    unlisted = _form_frame()
    channel = _ListReadingFormChannel()
    assert session_ask_frames("c", channel, listed, "s-1").first is listed
    assert session_ask_frames("c", channel, unlisted, "s-1").first == link_frame(unlisted, _CARD)


@pytest.mark.usefixtures("deployed")
def test_a_form_the_channel_renders_goes_rendered_with_the_link_behind_it() -> None:
    frame = _form_frame()
    frames = session_ask_frames("c", _FormChannel(), frame, "s-1")
    assert frames.first is frame
    assert frames.fallback == link_frame(frame, _CARD)


@pytest.mark.usefixtures("deployed")
@pytest.mark.parametrize(
    ("channel", "frame"),
    [
        pytest.param(_Channel(), _form_frame(), id="a-channel-that-delivers-no-forms"),
        pytest.param(_FormChannel(), _form_frame(_NESTED), id="a-schema-outside-the-subset"),
        pytest.param(_LimitedFormChannel(), _form_frame(), id="a-schema-past-the-channel-s-own-limit"),
        pytest.param(_FormChannel(), _form_frame(reactions={"field_changed": ["name"]}), id="a-reacting-form-unrouted"),
    ],
)
def test_a_form_the_channel_cannot_render_goes_as_the_link_alone(channel: _Channel, frame: ChannelDelivery) -> None:
    assert session_ask_frames("c", channel, frame, "s-1") == DeliveryFrames(
        first=link_frame(frame, _CARD), fallback=None
    )


@pytest.mark.usefixtures("deployed")
def test_a_reacting_form_on_a_channel_routing_reactions_goes_rendered() -> None:
    frame = _form_frame(reactions={"field_changed": ["name"]})
    assert session_ask_frames("c", _ReactingFormChannel(), frame, "s-1").first is frame


# -- the send: a typed refusal of the form falls to the link ---------------


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx) -> InteractionStore:
    return pending_question_store(monkeypatch, fake_redis, fake_client_ctx, "i-1")


@pytest.fixture
def pruned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def _prune(store: Any, interaction_id: str, group_id: str) -> str:
        calls.append(interaction_id)
        return "pruned"

    async def _emit(**kwargs: Any) -> None:
        calls.append(f"event:{kwargs['interaction_id']}")

    monkeypatch.setattr(delivery_module, "prune", _prune)
    monkeypatch.setattr(delivery_module, "emit_delivery_failed", _emit)
    return calls


async def _deliver(channel: _Channel, frames: DeliveryFrames) -> None:
    await deliver_with_retry(
        channel,
        frames,
        InteractionStore("tai:interactions"),
        delivery_window(300),
        channel="c",
        recipient="r-1",
        interaction_id="i-1",
        group="g-1",
        question="Fill this in",
        sensitive=False,
    )


def _form_and_link() -> DeliveryFrames:
    frame = _form_frame()
    return DeliveryFrames(first=frame, fallback=link_frame(frame, _CARD))


@pytest.mark.parametrize(
    "refusal",
    [ChannelInputError("no form key on this account"), ChannelDeliveryError("recipient takes no forms")],
    ids=["an-input-refusal", "a-delivery-refusal-not-retryable"],
)
async def test_a_typed_refusal_of_the_form_sends_the_link_in_the_same_delivery(
    pruned: list[str], refusal: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    channel = _FormChannel(failures=[refusal])
    await _deliver(channel, _form_and_link())
    assert [frame.answer_format for frame in channel.delivered] == ["form", "external"]
    assert channel.delivered[1].callback_url == _CARD
    assert pruned == []
    assert str(refusal) in caplog.text


async def test_the_link_s_own_attempts_are_counted_afresh(pruned: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTERACTIONS_DELIVERY_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("INTERACTIONS_DELIVERY_RETRY_BACKOFF_SECONDS", "0.001")
    reset_all_settings()
    transient = ChannelDeliveryError("busy", retryable=True)
    channel = _FormChannel(failures=[transient, ChannelInputError("no form key"), transient])
    await _deliver(channel, _form_and_link())
    assert [frame.answer_format for frame in channel.delivered] == ["form", "form", "external", "external"]
    assert pruned == []
    reset_all_settings()


@pytest.mark.parametrize(
    "failure",
    [ChannelDeliveryError("busy", retryable=True), RuntimeError("the plugin's own fault")],
    ids=["retryable-until-spent", "an-untyped-exception"],
)
async def test_every_other_end_of_the_form_s_send_is_terminal_and_sends_no_link(
    pruned: list[str], failure: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INTERACTIONS_DELIVERY_MAX_ATTEMPTS", "1")
    reset_all_settings()
    channel = _FormChannel(failures=[failure])
    with pytest.raises(type(failure)):
        await _deliver(channel, _form_and_link())
    assert [frame.answer_format for frame in channel.delivered] == ["form"]
    assert pruned == ["i-1", "event:i-1"]
    reset_all_settings()


async def test_the_link_s_own_failure_is_terminal(pruned: list[str]) -> None:
    channel = _FormChannel(failures=[ChannelInputError("no form key"), ChannelInputError("no links either")])
    with pytest.raises(ChannelInputError, match="no links either"):
        await _deliver(channel, _form_and_link())
    assert [frame.answer_format for frame in channel.delivered] == ["form", "external"]
    assert pruned == ["i-1", "event:i-1"]


async def test_a_frame_with_no_link_behind_it_ends_on_its_typed_refusal(pruned: list[str]) -> None:
    channel = _FormChannel(failures=[ChannelInputError("no form key")])
    with pytest.raises(ChannelInputError):
        await _deliver(channel, DeliveryFrames(first=_form_frame(), fallback=None))
    assert len(channel.delivered) == 1
    assert pruned == ["i-1", "event:i-1"]


async def test_a_form_past_its_deadline_sends_neither_frame(pruned: list[str]) -> None:
    past = _form_frame().model_copy(update={"timeout_at": datetime.now(UTC) - timedelta(seconds=1)})
    channel = _FormChannel()
    with pytest.raises(ChannelDeliveryError, match="already timed out"):
        await _deliver(channel, DeliveryFrames(first=past, fallback=link_frame(past, _CARD)))
    assert channel.delivered == []
    assert pruned == ["i-1", "event:i-1"]


# -- the raise: a session's form is checked as the inbox's -----------------


@pytest.fixture
def registered_channel() -> Iterator[None]:
    app._channel_registry.reset()
    with tai42_app.bound(app):
        tai42_app.channels.register("plain", _Channel())
        tai42_app.channels.register("listing", _ListReadingFormChannel())
        yield
    app._channel_registry.reset()


async def _validate(
    schema: dict[str, Any],
    *,
    session: str | None,
    reaction_tool: str | None = None,
    channel: str = "plain",
    data: dict[str, Any] | None = None,
) -> Any:
    return await validate_ask_arguments(
        "Fill this in",
        answer_format="form",
        options=None,
        schema=schema,
        data=data,
        pages=None,
        timeout=60,
        link=None,
        verifier=None,
        channel=channel,
        recipient=None,
        audience=None,
        mode="sync",
        expiry_at=None,
        to="user",
        payload=None,
        reaction_tool=reaction_tool,
        session=session,
    )


@pytest.mark.usefixtures("registered_channel")
@pytest.mark.parametrize("schema", [_FLAT, _NESTED], ids=["a-flat-form", "a-nested-form"])
async def test_a_session_s_form_is_raised_whatever_its_channel_renders(schema: dict[str, Any]) -> None:
    validation = await _validate(schema, session="s-1")
    assert validation.schema == schema


@pytest.mark.usefixtures("registered_channel")
async def test_a_session_s_form_no_answer_could_meet_is_refused_at_the_raise() -> None:
    with pytest.raises(ValueError, match="bounds no whole number can meet"):
        await _validate(
            {"type": "object", "properties": {"n": {"type": "integer", "minimum": 5, "maximum": 1}}}, session="s-1"
        )


@pytest.mark.usefixtures("registered_channel")
async def test_an_ask_of_a_run_that_is_no_session_keeps_the_raise_time_channel_check() -> None:
    with pytest.raises(ValueError, match="channel 'plain' does not deliver form questions"):
        await _validate(_FLAT, session=None)


@pytest.mark.usefixtures("registered_channel")
async def test_the_raise_time_channel_check_reads_the_fields_whose_choices_come_with_the_ask() -> None:
    validation = await _validate(_FLAT, session=None, channel="listing", data=_CHOICES)
    assert validation.schema == _FLAT
    with pytest.raises(ValueError, match="name has no choices"):
        await _validate(_FLAT, session=None, channel="listing")
