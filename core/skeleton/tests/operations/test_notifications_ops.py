"""Op-level oracles for the notifications operations.

``notify_user`` forwards every argument verbatim to the channels helper, returns the
bare confirmation string, and NEVER swallows a failure — mapping the helper's loud
errors to the operation's typed errors (ValueError→400, ChannelInputError→400,
NotImplementedError→501, ChannelDeliveryError→502/503 (retryable→503)). ``list_notifications`` reads the
sink, and the destructive
projection carries ``destructiveHint``.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from typing import cast

import pytest
from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    Channel,
    ChannelDeliveryError,
    ChannelInputError,
    ChannelNotification,
    ChannelTemplate,
    OptionSection,
    ReplyOption,
    SendOutcome,
)
from tai42_contract.errors import UnavailableError
from tai42_contract.interactions.models import (
    FormData,
    FormOption,
    FormPage,
    LocationElement,
    MediaItem,
    MediaKind,
    Wording,
)
from tai42_contract.manifest import ApiToolsConfig
from tests._helpers import AddressingChannel

from tai42_skeleton.app.instance import app
from tai42_skeleton.channels import notifications_sink
from tai42_skeleton.operations import (
    BadRequestError,
    ForbiddenError,
    NotSupportedError,
    OperationRegistry,
    UpstreamError,
    operation_metadata_of,
)
from tai42_skeleton.operations import notifications as notifications_ops
from tai42_skeleton.operations.projection import _make_tool, project_operations

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.principal_rows import principal_rows
from .._helpers import set_public_base_url


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    # the interactions surface is OFF with no Redis. These tests exercise the ON
    # feature, so configure its store — the fake connection still stands in; only the
    # presence gate reads this env var.
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")


@pytest.fixture(autouse=True)
def _principals(monkeypatch: pytest.MonkeyPatch) -> None:
    principal_rows(monkeypatch, {"alice": "human", "bob": "human", "root": "human", "robot": "service"})


@contextmanager
def _restricted(own_id: str, owner: str | None = None) -> Iterator[None]:
    """Bind a RESTRICTED owned-key caller isolated to its OWN id ``own_id``. The owner
    claim (a DISTINCT ``owner-of-{own_id}`` by default) is what MARKS the caller
    restricted, but the isolation identity is its own id — each key is its own island —
    so the write clamp scopes writes to ``own_id``, never the owner."""
    owner_claim = owner if owner is not None else f"owner-of-{own_id}"
    with bound_caller_identity(own_id, owner=owner_claim):
        yield


class _RichChannel(AddressingChannel):
    """A channel advertising media support that records the notifications it receives —
    a real target so the seam's substitution runs end-to-end through the op."""

    supports_media_notifications = True

    def __init__(self) -> None:
        self.notifications: list[ChannelNotification] = []

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        self.notifications.append(notification)
        return self.outcome(notification, [])


class _RecordingHelper:
    def __init__(self, *, raise_exc: Exception | None = None) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self._raise = raise_exc

    async def __call__(self, *args: object, **kwargs: object) -> None:
        self.calls.append((args, kwargs))
        if self._raise is not None:
            raise self._raise


# -- notify_user --------------


async def test_notify_user_forwards_arguments_and_confirms(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    result = await notifications_ops.notify_user("Deploy finished", channel="telegram", recipient="@ops")

    assert result == "notification sent via 'telegram'"
    assert helper.calls == [
        (
            ("Deploy finished",),
            {
                "channel": "telegram",
                "recipient": "@ops",
                "audience": None,
                "media": None,
                "template": None,
                "options": None,
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": None,
                "data": None,
                "pages": None,
                "form_tag": None,
                "wording": None,
            },
        )
    ]


async def test_notify_user_defaults_forwarded_and_maps_valueerror(monkeypatch: pytest.MonkeyPatch) -> None:
    # The op forwards ``channel=None``/``recipient=None`` verbatim; the helper's
    # missing-channel ValueError is mapped to a loud BadRequestError (400), never
    # swallowed.
    helper = _RecordingHelper(raise_exc=ValueError("no internal notifications surface configured; name a channel"))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(BadRequestError, match="no internal notifications surface configured"):
        await notifications_ops.notify_user("hello")

    assert helper.calls == [
        (
            ("hello",),
            {
                "channel": None,
                "recipient": None,
                "audience": None,
                "media": None,
                "template": None,
                "options": None,
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": None,
                "data": None,
                "pages": None,
                "form_tag": None,
                "wording": None,
            },
        )
    ]


async def test_notify_user_rejects_caller_sender_identity_as_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # sender_identity is internal to the conversation bridge: a caller-supplied value is
    # a 400 BEFORE any send, so the channels helper is never reached.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(BadRequestError, match="sender_identity is set internally"):
        await notifications_ops.notify_user("hi", channel="telegram", sender_identity="+15550001")

    assert helper.calls == []


async def test_notify_user_channel_omitted_records_to_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    result = await notifications_ops.notify_user("hi")

    assert result == "notification recorded to the internal sink"


async def test_notify_user_propagates_delivery_failure_as_502(monkeypatch: pytest.MonkeyPatch) -> None:
    # A permanent delivery refusal (retryable defaults False) is the non-retryable 502.
    helper = _RecordingHelper(raise_exc=ChannelDeliveryError("provider unreachable"))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(UpstreamError, match="provider unreachable"):
        await notifications_ops.notify_user("hello", channel="telegram")


async def test_notify_user_retryable_delivery_failure_maps_to_503_with_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A transient delivery failure the medium said to retry after N seconds is a 503,
    # distinct from the permanent 502, and the wait is propagated in the error's extra so
    # a caller can honor it.
    helper = _RecordingHelper(raise_exc=ChannelDeliveryError("rate limited", retryable=True, retry_after=12.0))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(UnavailableError, match="rate limited") as exc_info:
        await notifications_ops.notify_user("hello", channel="telegram")
    assert exc_info.value.extra == {"retry_after": 12.0}


async def test_notify_user_retryable_delivery_failure_without_retry_after_maps_to_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A transient failure with no medium-supplied retry_after is still a 503, carrying no
    # retry_after key — nothing to propagate.
    helper = _RecordingHelper(raise_exc=ChannelDeliveryError("transient blip", retryable=True))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(UnavailableError, match="transient blip") as exc_info:
        await notifications_ops.notify_user("hello", channel="telegram")
    assert exc_info.value.extra == {}


async def test_notify_user_permanent_input_refusal_maps_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # A channel's permanent refusal of the input's shape (retrying cannot succeed) is a
    # client error (400), never the 502 a permanent delivery failure maps to.
    helper = _RecordingHelper(raise_exc=ChannelInputError("cannot render a data: image URL"))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(BadRequestError, match="data: image URL"):
        await notifications_ops.notify_user("hello", channel="web")


async def test_notify_user_channel_cannot_notify_is_501(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper(raise_exc=NotImplementedError("this channel cannot notify"))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(NotSupportedError, match="cannot notify"):
        await notifications_ops.notify_user("hello", channel="webhook")


async def test_notify_user_forwards_media_and_template(monkeypatch: pytest.MonkeyPatch) -> None:
    # The two richer-send fields are forwarded verbatim to the channels helper.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)
    media = [MediaItem(kind=MediaKind.IMAGE, url="https://example.com/a.png")]
    template = ChannelTemplate(name="status_update", language="en_US", parameters={"body": ["A-42"]})

    await notifications_ops.notify_user("hi", channel="whatsapp", media=media)
    await notifications_ops.notify_user("done", channel="whatsapp", template=template)

    assert helper.calls == [
        (
            ("hi",),
            {
                "channel": "whatsapp",
                "recipient": None,
                "audience": None,
                "media": media,
                "template": None,
                "options": None,
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": None,
                "data": None,
                "pages": None,
                "form_tag": None,
                "wording": None,
            },
        ),
        (
            ("done",),
            {
                "channel": "whatsapp",
                "recipient": None,
                "audience": None,
                "media": None,
                "template": template,
                "options": None,
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": None,
                "data": None,
                "pages": None,
                "form_tag": None,
                "wording": None,
            },
        ),
    ]


async def test_notify_user_forwards_schema_and_form_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    # A form send's schema and its caller-set opaque per-send tag are forwarded verbatim to the
    # channels helper.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)
    schema = {"type": "object", "properties": {"size": {"type": "string"}}}

    await notifications_ops.notify_user("fill this in", channel="whatsapp", schema=schema, form_tag="ref-42")

    assert helper.calls == [
        (
            ("fill this in",),
            {
                "channel": "whatsapp",
                "recipient": None,
                "audience": None,
                "media": None,
                "template": None,
                "options": None,
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": schema,
                "data": None,
                "pages": None,
                "form_tag": "ref-42",
                "wording": None,
            },
        )
    ]


_DATA_PNG = "data:image/png;base64," + base64.b64encode(bytes.fromhex("89504e470d0a1a0a")).decode()


async def test_notify_user_data_image_without_public_base_url_is_400(monkeypatch) -> None:
    # End-to-end through the REAL seam: a data:image needs an absolute url to reach a
    # channel; with no public base url the seam raises ChannelInputError and the op maps
    # it to a 400 naming the setting — never a silent drop, and never sends.

    set_public_base_url(monkeypatch, None)
    channel = _RichChannel()
    app._channel_registry.reset()
    tai42_app.channels.register("whatsapp", cast(Channel, channel))
    try:
        with pytest.raises(BadRequestError, match="TAI_PUBLIC_BASE_URL"):
            await notifications_ops.notify_user(
                "hi", channel="whatsapp", media=[MediaItem(kind=MediaKind.IMAGE, url=_DATA_PNG)]
            )
        assert channel.notifications == []  # the send was never reached
    finally:
        app._channel_registry.reset()


async def test_notify_user_dict_media_substituted_end_to_end(monkeypatch, fake_redis, sink_redis) -> None:
    # The HTTP door hands the op ``media`` as plain dicts (``model_dump`` of the validated
    # body); this drives the op with dicts, as that door does, all the way through the REAL
    # seam. A dict data:image is stored by reference and the channel receives an ABSOLUTE
    # served url — never a ``.kind`` AttributeError on the raw dict.
    from tai42_skeleton.channels import notify as notify_seam
    from tai42_skeleton.interactions import media as media_module

    set_public_base_url(monkeypatch, "https://box.example")

    @asynccontextmanager
    async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield fake_redis

    monkeypatch.setattr(notify_seam, "client_ctx", _ctx)
    monkeypatch.setattr(media_module.secrets, "token_urlsafe", lambda n: "N" * 43)

    channel = _RichChannel()
    app._channel_registry.reset()
    tai42_app.channels.register("whatsapp", cast(Channel, channel))
    try:
        result = await notifications_ops.notify_user(
            "hi",
            channel="whatsapp",
            # The HTTP door hands the op ``model_dump`` dicts, not MediaItem objects.
            media=cast(
                "list[MediaItem]",
                [
                    {"kind": "link", "url": "https://example.com/doc", "caption": "a link"},
                    {"kind": "image", "url": _DATA_PNG},
                ],
            ),
        )
        assert result == "notification sent via 'whatsapp'"
        forwarded = channel.notifications[0].media
        assert forwarded is not None
        assert forwarded[0] == MediaItem(kind=MediaKind.LINK, url="https://example.com/doc", caption="a link")
        assert forwarded[1].url == "https://box.example/api/interactions/media/" + "N" * 43
    finally:
        app._channel_registry.reset()


async def test_notify_user_forwards_options(monkeypatch: pytest.MonkeyPatch) -> None:
    # The options field is forwarded verbatim to the channels helper.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    await notifications_ops.notify_user(
        "pick one", channel="web", options=[ReplyOption(text="Item A"), ReplyOption(text="Item B")]
    )

    assert helper.calls == [
        (
            ("pick one",),
            {
                "channel": "web",
                "recipient": None,
                "audience": None,
                "media": None,
                "template": None,
                "options": [ReplyOption(text="Item A"), ReplyOption(text="Item B")],
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": None,
                "data": None,
                "pages": None,
                "form_tag": None,
                "wording": None,
            },
        )
    ]


async def test_notify_user_forwards_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    # The ask-less form's answer schema is forwarded verbatim to the channels helper,
    # exactly as the other richer-send fields are.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}

    await notifications_ops.notify_user("fill this in", channel="web", schema=schema)

    assert helper.calls == [
        (
            ("fill this in",),
            {
                "channel": "web",
                "recipient": None,
                "audience": None,
                "media": None,
                "template": None,
                "options": None,
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": schema,
                "data": None,
                "pages": None,
                "form_tag": None,
                "wording": None,
            },
        )
    ]


async def test_notify_user_forwards_full_vocabulary(monkeypatch: pytest.MonkeyPatch) -> None:
    # Full parity with the turn answer path: location/sections/header/footer are forwarded
    # verbatim to the channels helper alongside the earlier rich fields.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)
    location = LocationElement(latitude=51.5, longitude=-0.12, name="HQ")
    sections = [OptionSection(title="Pick one", rows=[ReplyOption(text="Item A")])]
    header = MediaItem(kind=MediaKind.IMAGE, url="https://example.com/h.png")

    await notifications_ops.notify_user(
        "choose", channel="web", location=location, sections=sections, header=header, footer="thanks"
    )

    assert helper.calls == [
        (
            ("choose",),
            {
                "channel": "web",
                "recipient": None,
                "audience": None,
                "media": None,
                "template": None,
                "options": None,
                "location": location,
                "sections": sections,
                "header": header,
                "footer": "thanks",
                "schema": None,
                "data": None,
                "pages": None,
                "form_tag": None,
                "wording": None,
            },
        )
    ]


async def test_notify_user_forwards_form_data_and_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    # The ask-less form's per-send data/pages are forwarded verbatim to the channels helper
    # alongside the schema, exactly as the other richer-send fields are.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    data = FormData(values={"name": "Ada"}, options={"name": [FormOption(value="Ada")]})
    pages = [FormPage(title="You", fields=["name"])]

    await notifications_ops.notify_user("fill this in", channel="web", schema=schema, data=data, pages=pages)

    assert helper.calls == [
        (
            ("fill this in",),
            {
                "channel": "web",
                "recipient": None,
                "audience": None,
                "media": None,
                "template": None,
                "options": None,
                "location": None,
                "sections": None,
                "header": None,
                "footer": None,
                "schema": schema,
                "data": data,
                "pages": pages,
                "form_tag": None,
                "wording": None,
            },
        )
    ]


async def test_notify_user_forwards_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    # A form send's platform-drawn chrome rides the wording catalogue and is forwarded verbatim to
    # the channels helper alongside the other fields.
    helper = _RecordingHelper()
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    wording = Wording.model_validate({"form": {"open": "Fill in", "cancel": "Dismiss", "title": "Your details"}})

    await notifications_ops.notify_user("fill this in", channel="web", schema=schema, wording=wording)

    call = helper.calls[0][1]
    assert call["wording"] == wording


def test_notify_user_projected_tool_carries_form_data_and_pages() -> None:
    # The MCP-projected tool derives its schema from the operation function signature, so the
    # appended data/pages parameters ride the projected notify_user tool with no separate wiring.
    op = operation_metadata_of(notifications_ops.notify_user)
    projected = _make_tool(op)

    params = projected.__signature__.parameters
    assert "data" in params
    assert "pages" in params
    assert projected.__annotations__["data"] == (FormData | None)
    assert projected.__annotations__["pages"] == (list[FormPage] | None)


def test_notifyuser_model_enforces_composition_matrix() -> None:
    # The composition matrix is enforced ON the operator request model itself (the shared
    # check_interactive_composition, reused not duplicated), so a bad combination is a clean
    # request-boundary ValidationError → 400 — parity with the turn AnswerPart.
    section = OptionSection(title="Pick", rows=[ReplyOption(text="A")])
    header = MediaItem(kind=MediaKind.IMAGE, url="https://example.com/h.png")

    # options XOR sections — one choice surface.
    with pytest.raises(ValidationError, match="options and sections are mutually exclusive"):
        notifications_ops.NotifyUser(message="hi", options=[ReplyOption(text="A")], sections=[section])
    # schema excludes a choice surface.
    with pytest.raises(ValidationError, match="mutually exclusive"):
        notifications_ops.NotifyUser(message="hi", schema={"type": "object"}, sections=[section])
    # header/footer require a choice surface.
    with pytest.raises(ValidationError, match="header requires options or sections"):
        notifications_ops.NotifyUser(message="hi", header=header)
    with pytest.raises(ValidationError, match="footer requires options or sections"):
        notifications_ops.NotifyUser(message="hi", footer="ps")
    # template is the standalone out-of-window send.
    with pytest.raises(ValidationError, match="sections and template are mutually exclusive"):
        notifications_ops.NotifyUser(
            message="hi",
            template=ChannelTemplate(name="t", language="en_US"),
            sections=[section],
        )
    # A valid sectioned interactive message with a header/footer composes cleanly.
    ok = notifications_ops.NotifyUser(message="pick", sections=[section], header=header, footer="thanks")
    assert ok.sections == [section]
    assert ok.header == header
    assert ok.footer == "thanks"
    # A blank message may ride a location alone (content-only send).
    assert notifications_ops.NotifyUser(message="", location=LocationElement(latitude=1.0, longitude=2.0)).message == ""


def test_notifyuser_options_description_is_accurate_for_the_extended_model() -> None:
    # Regression on the stale field description: with sections now a real field, the options
    # description names the true exclusivity set (template, sections and schema) and the
    # media/location combination — never a forward-reference to a missing field.
    desc = notifications_ops.NotifyUser.model_fields["options"].description
    assert desc is not None
    assert "mutually exclusive with template, sections and schema" in desc.lower()
    assert "may combine with media and location" in desc.lower()


async def test_notify_user_schema_capability_gap_maps_not_implemented_to_501(monkeypatch: pytest.MonkeyPatch) -> None:
    # A channel that does not advertise supports_form_notifications is the same 501
    # capability-gap vocabulary the other richer-send fields map to.
    helper = _RecordingHelper(raise_exc=NotImplementedError("channel 'telegram' does not support form notifications"))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(NotSupportedError, match="does not support form notifications"):
        await notifications_ops.notify_user(
            "fill this in", channel="telegram", schema={"type": "object", "properties": {"n": {"type": "string"}}}
        )


async def test_notify_user_media_without_channel_maps_valueerror_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # The helper's channel=None refusal for media/template surfaces as a loud 400.
    helper = _RecordingHelper(raise_exc=ValueError("media and template require a named channel; the internal sink..."))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(BadRequestError, match="require a named channel"):
        await notifications_ops.notify_user(
            "photo", media=[MediaItem(kind=MediaKind.IMAGE, url="https://example.com/a.png")]
        )


async def test_notify_user_capability_gap_maps_not_implemented_to_501(monkeypatch: pytest.MonkeyPatch) -> None:
    # A channel that does not advertise the media/template capability is a 501 capability
    # gap — the same 501 vocabulary as a channel that cannot notify at all.
    helper = _RecordingHelper(raise_exc=NotImplementedError("channel 'telegram' does not support media notifications"))
    monkeypatch.setattr(notifications_ops, "_notify_user", helper)

    with pytest.raises(NotSupportedError, match="does not support media notifications"):
        await notifications_ops.notify_user(
            "photo", channel="telegram", media=[MediaItem(kind=MediaKind.IMAGE, url="https://example.com/a.png")]
        )


# -- the one write clamp on the note's door -----------------------------------
# Exercised end-to-end through the operation door over the REAL channels helper +
# sink (no monkeypatched helper), so the clamp is proven on the operation surface.


class _RecordingChannel(AddressingChannel):
    """Records every notification handed to ``notify`` — proves whether the channel
    path was reached. ``notify_user`` never calls ``deliver`` (that is the ``ask``
    surface), so its protocol stub asserts if ever reached."""

    def __init__(self) -> None:
        self.notifications: list[ChannelNotification] = []

    async def deliver(self, delivery: object) -> SendOutcome:
        raise AssertionError("notify_user must never call deliver")

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        self.notifications.append(notification)
        return self.outcome(notification, [])


@pytest.mark.parametrize("writer", [{"user_id": "bob"}, {"user_id": "k-bob", "owner": "bob"}], ids=["account", "key"])
@pytest.mark.parametrize("channel", [None, "fake"], ids=["sink", "channel"])
async def test_a_member_naming_another_person_is_a_403_before_any_write_or_send(
    sink_redis, writer: dict, channel: str | None
) -> None:
    app._channel_registry.reset()
    recording = _RecordingChannel()
    tai42_app.channels.register("fake", recording)
    try:
        with (
            bound_caller_identity(**writer),
            pytest.raises(ForbiddenError, match="a write may address only a principal of the writer's own person"),
        ):
            await notifications_ops.notify_user("hi alice", channel=channel, audience="alice")
    finally:
        app._channel_registry.reset()

    assert recording.notifications == []
    assert await notifications_sink.read_notifications("alice", deployment_wide=True) == []


@pytest.mark.parametrize(
    "writer",
    [{"user_id": "root", "is_admin": True}, {"user_id": "k-bob", "owner": "bob"}],
    ids=["administrator", "member-key"],
)
async def test_an_audience_naming_no_principal_is_a_400(sink_redis, writer: dict) -> None:
    with bound_caller_identity(**writer), pytest.raises(BadRequestError, match="audience ghost names no principal"):
        await notifications_ops.notify_user("hi", audience="ghost")


async def test_a_member_key_s_unaddressed_note_lands_on_its_principal_and_its_own_feed(sink_redis) -> None:
    with _restricted("k-bob", owner="bob"):
        await notifications_ops.notify_user("status")

    (record,) = await notifications_sink.read_notifications("bob", deployment_wide=False)
    assert (record["audience"], record["owner"], record["key"]) == ("bob", "bob", "k-bob")
    assert await notifications_sink.read_notifications("k-bob", deployment_wide=False) == [record]


async def test_an_administrator_may_address_any_principal(sink_redis) -> None:
    with bound_caller_identity("root", is_admin=True):
        await notifications_ops.notify_user("hi alice", audience="alice")

    (record,) = await notifications_sink.read_notifications("alice", deployment_wide=False)
    assert (record["audience"], record["owner"]) == ("alice", "root")


# -- list_notifications: the read per principal --------------------------------


async def _write(writer: dict | None, message: str, audience: str | None = None) -> None:
    if writer is None:
        await notifications_ops.notify_user(message, audience=audience)
        return
    with bound_caller_identity(**writer):
        await notifications_ops.notify_user(message, audience=audience)


async def _read_as(**reader) -> list[str]:
    with bound_caller_identity(**reader):
        listing = await notifications_ops.list_notifications()
    return [record["message"] for record in listing["notifications"]]


async def test_each_caller_reads_only_what_the_one_check_lets_them(sink_redis) -> None:
    await _write({"user_id": "bob"}, "bob-account")
    await _write({"user_id": "k-bob", "owner": "bob"}, "bob-key")
    await _write({"user_id": "root", "is_admin": True}, "admin-broadcast")
    await _write({"user_id": "root", "is_admin": True}, "for-alice", audience="alice")
    await _write({"user_id": "root", "is_admin": True}, "for-robot", audience="robot")

    # The member reads what they wrote, through the account, newest-first.
    assert await _read_as(user_id="bob") == ["bob-key", "bob-account"]
    # The member's restricted key reads what its own acts wrote and nothing else of theirs.
    assert await _read_as(user_id="k-bob", owner="bob") == ["bob-key"]
    # The addressee reads what is addressed to them, nothing deployment-wide.
    assert await _read_as(user_id="alice") == ["for-alice"]
    # An administrator reads their own feed and the deployment-wide one — the service
    # principal's record among it — and never another person's records.
    assert await _read_as(user_id="root", is_admin=True) == ["for-robot", "for-alice", "admin-broadcast"]
    assert await _read_as(user_id="other-admin", is_admin=True) == ["for-robot", "admin-broadcast"]


async def test_the_read_needs_a_bound_principal(sink_redis) -> None:
    with pytest.raises(RuntimeError, match="none is bound"):
        await notifications_ops.list_notifications()


# -- projection ---------------------------------------------------------------


def test_notify_user_projects_with_destructive_hint() -> None:
    # notify_user is destructive (an external side-effect) — off the default surface
    # but includable; when projected it carries the destructiveHint annotation.
    reg = OperationRegistry()
    reg.register(operation_metadata_of(notifications_ops.notify_user))

    class _Rec:
        def __init__(self) -> None:
            self.registered: dict[str, dict] = {}

        def tool(self, *, force, name, tags, annotations, meta):
            self.registered[name] = {"annotations": annotations}
            return lambda fn: fn

    class _App:
        def __init__(self) -> None:
            self.tools = _Rec()

    app = _App()
    names = project_operations(app, ApiToolsConfig(expose_destructive=True), registry=reg)
    assert "notify_user" in names
    assert app.tools.registered["notify_user"]["annotations"].destructiveHint is True


# -- the store-unconfigured OFF gate ------------------------------------
# The internal feed lives on the interactions Redis; with none configured the read is
# honestly empty and a channel-less send refuses with the feature's named 501. Force
# OFF by delenv-ing BOTH vars, overriding the autouse setenv.


async def test_list_notifications_off_when_store_unconfigured_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no store the honest answer is the empty collection — no store touched.
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    assert await notifications_ops.list_notifications() == {"notifications": []}


async def test_notify_user_off_when_store_unconfigured_raises_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    # A channel-less send targets the internal sink; with no store it refuses with the
    # named 501 code, served by the boundary guard at the sole feed writer
    # (record_notification) — the record write is the first store access on this path.
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    with pytest.raises(NotSupportedError) as exc_info:
        await notifications_ops.notify_user("status update", channel=None)
    assert exc_info.value.extra["code"] == "interactions-not-configured"


@pytest.mark.parametrize(
    "writer",
    [{"user_id": "k-bob", "owner": "bob"}, {"user_id": "root", "is_admin": True}, None],
    ids=["member", "administrator", "platform"],
)
async def test_notify_user_off_channel_send_refuses_before_delivery(
    monkeypatch: pytest.MonkeyPatch, writer: dict | None
) -> None:
    # Every channel send records to the in-app feed too, so with the interactions store
    # OFF that feed write refuses with the named 501 at the boundary guard BEFORE the
    # channel is notified — no phantom feed entry, no partial delivery. This pins the
    # gate at the store-access choke point, not only the channel-less path.
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    app._channel_registry.reset()
    channel = _RecordingChannel()
    tai42_app.channels.register("fake", channel)
    try:
        with (
            bound_caller_identity(**writer) if writer is not None else nullcontext(),
            pytest.raises(NotSupportedError) as exc_info,
        ):
            await notifications_ops.notify_user("status", channel="fake")
    finally:
        app._channel_registry.reset()

    assert exc_info.value.extra["code"] == "interactions-not-configured"
    # The channel was NEVER notified — the refuse fires before delivery.
    assert channel.notifications == []
