"""The rich-send capability table both channel gates read, the message-reaction gate and the per-part channel check."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, cast

import pytest
from tai42_contract.channels import Channel, ChannelTemplate, MessageReaction
from tests._fakes.addressing_channels import NotifyRecordingChannel

from tai42_skeleton.channels.capabilities import (
    RICH_CAPABILITIES,
    check_channel_part,
    message_reactor,
    unsupported_capability,
)


class _TextOnly(NotifyRecordingChannel):
    """A neutral channel that advertises no rich capability (it declares no flag at all)."""


class _Interactive(NotifyRecordingChannel):
    supports_interactive_notifications = True


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("media", ("media", "media")),
        ("location", ("location", "location")),
        ("template", ("template", "template")),
        ("options", ("interactive options", "interactive")),
        ("sections", ("interactive sections", "interactive")),
        ("schema", ("form", "form")),
    ],
)
def test_a_set_field_a_channel_lacks_names_its_label_and_word(field: str, expected: tuple[str, str]) -> None:
    assert unsupported_capability(_TextOnly(), {field: object()}) == expected


def test_unset_and_ungated_fields_pass() -> None:
    values: dict[str, Any] = {field: None for field, *_ in RICH_CAPABILITIES}
    values.update(header="h", footer="f", data={"k": 1}, pages=[1])
    assert unsupported_capability(_TextOnly(), values) is None


def test_an_advertised_flag_admits_its_fields_and_the_first_miss_wins() -> None:
    channel = _Interactive()
    assert unsupported_capability(channel, {"options": [1], "sections": [1]}) is None
    assert unsupported_capability(channel, {"options": [1], "schema": {}, "media": [1]}) == (
        "media",
        "media",
    )


# -- the message-reaction gate --------------------------------------------------


class _Reacting:
    supports_message_reactions = True

    async def react_to_message(self, reaction: MessageReaction) -> None: ...


class _FlaglessReacting:
    """Holds the method and does not advertise it."""

    async def react_to_message(self, reaction: MessageReaction) -> None: ...


def test_the_reaction_gate_answers_the_method_of_a_channel_that_advertises_it() -> None:
    channel = _Reacting()

    assert message_reactor(channel, "acme") == channel.react_to_message


@pytest.mark.parametrize("channel", [_TextOnly(), _FlaglessReacting()])
def test_the_reaction_gate_refuses_a_channel_without_the_flag(channel: object) -> None:
    with pytest.raises(NotImplementedError, match=r"^channel 'acme' does not support message reactions$"):
        message_reactor(channel, "acme")


# -- the per-part channel check -------------------------------------------------


class _CheckingChannel:
    """Records every call to its template and form hooks; refuses a template carrying ``reject``."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def validate_template(self, template: ChannelTemplate) -> None:
        self.calls.append(("template", template))
        if template.parameters and "reject" in template.parameters:
            raise ValueError("template parameter 'reject' has no slot")

    def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
        self.calls.append(("form", schema, question, option_fields))


_FORM = {"type": "object", "properties": {"city": {"type": "string"}}}


def test_check_channel_part_calls_the_template_hook_for_a_template():
    channel = _CheckingChannel()
    template = ChannelTemplate(name="status_update", language="en_US", parameters={"ref": "A-42"})

    check_channel_part(cast("Channel", channel), message="ready", template=template, schema=None, option_fields=())

    assert channel.calls == [("template", template)]


def test_check_channel_part_runs_the_form_check_with_the_given_message_and_option_fields():
    channel = _CheckingChannel()

    check_channel_part(
        cast("Channel", channel), message="which city?", template=None, schema=_FORM, option_fields={"city"}
    )

    assert channel.calls == [("form", _FORM, "which city?", {"city"})]


def test_check_channel_part_refuses_a_form_outside_the_subset():
    channel = _CheckingChannel()

    with pytest.raises(ValueError, match="'address'"):
        check_channel_part(
            cast("Channel", channel),
            message="where?",
            template=None,
            schema={"type": "object", "properties": {"address": {"type": "object"}}},
            option_fields=(),
        )
    assert channel.calls == []


def test_check_channel_part_checks_nothing_for_a_part_with_neither():
    channel = _CheckingChannel()

    check_channel_part(cast("Channel", channel), message="hello", template=None, schema=None, option_fields=())

    assert channel.calls == []


def test_check_channel_part_passes_a_template_through_a_channel_without_the_hook():
    template = ChannelTemplate(name="status_update", language="en_US", parameters={"reject": True})

    check_channel_part(cast("Channel", _TextOnly()), message="ready", template=template, schema=None, option_fields=())


def test_check_channel_part_raises_the_hook_refusal_unchanged():
    channel = _CheckingChannel()
    template = ChannelTemplate(name="status_update", language="en_US", parameters={"reject": True})

    with pytest.raises(ValueError, match=r"^template parameter 'reject' has no slot$"):
        check_channel_part(cast("Channel", channel), message="ready", template=template, schema=None, option_fields=())
