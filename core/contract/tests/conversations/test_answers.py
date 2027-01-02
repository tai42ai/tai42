"""Tests for the turn outcome: ``AnswerPart`` (the rich multi-message part),
``ConversationAnswer`` and its ordered ``parts``, and ``joined_answer_text``."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

# -- ConversationAnswer (status) ------------------------------------------------


def test_conversation_answer_is_frozen_and_carries_status():
    from tai42_contract.conversations import ConversationAnswer

    answer = ConversationAnswer(message_id="m-1", thread_id="bridge:r:u", status="answered", answer="the reply")
    assert answer.status == "answered"
    with pytest.raises(ValidationError):
        answer.answer = "changed"


def test_conversation_answer_rejects_unknown_status():
    from tai42_contract.conversations import ConversationAnswer

    bad: dict[str, Any] = {"message_id": "m-1", "thread_id": "t", "status": "maybe", "answer": "x"}
    with pytest.raises(ValidationError):
        ConversationAnswer(**bad)


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_conversation_answer_rejects_blank_answer(blank: str):
    from tai42_contract.conversations import ConversationAnswer

    with pytest.raises(ValidationError):
        ConversationAnswer(message_id="m-1", thread_id="t", status="error", answer=blank)


def test_conversation_answer_requires_answer_text_when_answered():
    from tai42_contract.conversations import ConversationAnswer

    body: dict[str, Any] = {"message_id": "m-1", "thread_id": "t", "status": "answered", "answer": None}
    with pytest.raises(ValidationError, match=r"carries answer text"):
        ConversationAnswer(**body)


def test_conversation_answer_error_may_carry_no_answer():
    from tai42_contract.conversations import ConversationAnswer

    failed = ConversationAnswer(message_id="m-1", thread_id="t", status="error")
    assert failed.answer is None
    assert failed.model_dump(exclude_none=True) == {"message_id": "m-1", "thread_id": "t", "status": "error"}


def test_conversation_answer_error_without_answer_carries_no_parts():
    from tai42_contract.conversations import AnswerPart, ConversationAnswer
    from tai42_contract.interactions.models import MediaItem, MediaKind

    media_only = AnswerPart(message="", media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")])
    with pytest.raises(ValidationError, match=r"error answer with no answer text carries no parts"):
        ConversationAnswer(message_id="m-1", thread_id="t", status="error", parts=[media_only])


def test_conversation_answer_silent_carries_no_answer_text():
    from tai42_contract.conversations import ConversationAnswer

    silent = ConversationAnswer(message_id="m-1", thread_id="t", status="silent")
    assert silent.status == "silent"
    assert silent.answer is None


@pytest.mark.parametrize("answer", ["some text", "", "   "])
def test_conversation_answer_silent_rejects_any_answer_field(answer: str):
    from tai42_contract.conversations import ConversationAnswer

    with pytest.raises(ValidationError, match=r"silent answer carries no answer text"):
        ConversationAnswer(message_id="m-1", thread_id="t", status="silent", answer=answer)


# -- AnswerPart (the rich multi-message part shape) -----------------------------


def _part_form_schema() -> dict[str, Any]:
    return {"type": "object", "properties": {"size": {"type": "string"}}}


def test_answer_part_is_a_text_only_part():
    from tai42_contract.conversations import AnswerPart

    part = AnswerPart(message="just text")
    assert part.message == "just text"
    assert part.is_plain_text()


def test_answer_part_carries_media_and_options():
    from tai42_contract.channels import ReplyOption
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import MediaItem, MediaKind

    part = AnswerPart(
        message="here is the chart",
        media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")],
        options=[ReplyOption(text="Yes"), ReplyOption(text="No")],
    )
    assert not part.is_plain_text()
    assert part.media is not None
    assert part.media[0].url == "https://cdn.example/c.png"
    assert part.options == [ReplyOption(text="Yes"), ReplyOption(text="No")]


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_answer_part_rejects_a_blank_message(blank: str):
    from tai42_contract.conversations import AnswerPart

    with pytest.raises(ValidationError, match=r"message must be non-blank"):
        AnswerPart(message=blank)


def test_answer_part_is_strict_from_birth_unknown_key_refused():
    from tai42_contract.conversations import AnswerPart

    # extra="forbid": a NEW authoring surface never silently drops an unknown key.
    with pytest.raises(ValidationError):
        # recipient is per-delivery, not per-part
        AnswerPart.model_validate({"message": "hi", "recipient": "+15550001111"})


def test_answer_part_takes_a_handed_on_file_without_its_conversion():
    from tai42_contract.channels import ReplyOption
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import ConvertedMedia, MediaItem, MediaKind

    sent = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")
    handed = sent.model_copy(update={"converted": ConvertedMedia(error="the file is gone")}).model_dump(mode="json")
    assert AnswerPart.model_validate({"message": "the chart", "media": [handed]}).media == [sent]
    choice = {"message": "pick", "header": handed, "options": [ReplyOption(text="Yes")]}
    assert AnswerPart.model_validate(choice).header == sent


def test_answer_part_media_and_template_are_exclusive():
    from tai42_contract.channels import ChannelTemplate
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import MediaItem, MediaKind

    with pytest.raises(ValidationError, match=r"media and template are mutually exclusive"):
        AnswerPart(
            message="hi",
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")],
            template=ChannelTemplate(name="t", language="en"),
        )


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_answer_part_media_only_message_may_be_blank(blank: str):
    # A media-only part: a caption-less image carries the content, message may be blank/omitted.
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import MediaItem, MediaKind

    part = AnswerPart(message=blank, media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")])
    assert part.message == blank
    assert not part.is_plain_text()  # media makes it a rich part, never dropped from parts
    assert AnswerPart(media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")]).message == ""


def test_answer_part_media_only_carries_no_options():
    from tai42_contract.channels import ReplyOption
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import MediaItem, MediaKind

    with pytest.raises(ValidationError, match=r"content-only .* carries no options"):
        AnswerPart(
            message="",
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")],
            options=[ReplyOption(text="Yes")],
        )


def test_answer_part_carries_a_form_schema():
    # An ask-less form part: the message is the form's prompt, the schema the fillable
    # form; the participant's submission enters the conversation as a participant message.
    from tai42_contract.conversations import AnswerPart

    part = AnswerPart(message="tell us your size", schema=_part_form_schema())
    assert part.schema == _part_form_schema()
    assert not part.is_plain_text()
    assert AnswerPart(message="hi").schema is None


def test_answer_part_schema_rejects_present_but_empty_dict():
    from tai42_contract.conversations import AnswerPart

    with pytest.raises(ValidationError, match=r"non-empty dict"):
        AnswerPart(message="hi", schema={})


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_answer_part_schema_requires_a_non_blank_message(blank: str):
    # A form needs a prompt: a media-only (blank-message) part carries no schema.
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import MediaItem, MediaKind

    with pytest.raises(ValidationError, match=r"carries no schema; a form needs a prompt"):
        AnswerPart(
            message=blank,
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")],
            schema=_part_form_schema(),
        )


def test_answer_part_schema_and_template_are_exclusive():
    from tai42_contract.channels import ChannelTemplate
    from tai42_contract.conversations import AnswerPart

    with pytest.raises(ValidationError, match=r"schema and template are mutually exclusive"):
        AnswerPart(message="hi", schema=_part_form_schema(), template=ChannelTemplate(name="t", language="en"))


def test_answer_part_schema_and_options_are_exclusive():
    # One message carries ONE interactive surface: a form's fields or a tap list, never both.
    from tai42_contract.channels import ReplyOption
    from tai42_contract.conversations import AnswerPart

    with pytest.raises(ValidationError, match=r"schema and options are mutually exclusive"):
        AnswerPart(message="hi", schema=_part_form_schema(), options=[ReplyOption(text="Yes")])


def test_answer_part_schema_may_combine_with_media():
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import MediaItem, MediaKind

    part = AnswerPart(
        message="pick from the chart",
        media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")],
        schema=_part_form_schema(),
    )
    assert part.media is not None
    assert part.schema == _part_form_schema()


def test_answer_part_carries_form_prefill_data_and_pages():
    # A reply part can open its form ALREADY FILLED IN: per-send prefill (values +
    # option lists) and a stepped-page layout ride the same form part as its schema.
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import FieldElement, FormData, FormPage

    part = AnswerPart(
        message="tell us your size",
        schema=_part_form_schema(),
        data=FormData(values={"size": "M"}),
        pages=[FormPage(title="Details", elements=[FieldElement(kind="field", name="size")])],
    )
    assert part.data is not None
    assert part.data.values == {"size": "M"}
    assert part.pages is not None
    assert part.pages[0].field_names == ("size",)
    assert not part.is_plain_text()


def test_answer_part_data_and_pages_still_forbid_unknown_keys():
    # The new prefill surface does not loosen strictness: an unknown key is still refused.
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import FormData

    with pytest.raises(ValidationError):
        AnswerPart.model_validate(
            {
                "message": "tell us your size",
                "schema": _part_form_schema(),
                "data": FormData(values={"size": "M"}),
                "surprise": "nope",
            }
        )


def test_answer_part_data_rides_a_form_part_only():
    # ``data``/``pages`` enrich a form's schema; on a non-form part they name a form that
    # is not there and are refused loudly, never silently dropped.
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import FieldElement, FormData, FormPage

    with pytest.raises(ValidationError, match=r"data rides a form part"):
        AnswerPart(message="hi", data=FormData(values={"size": "M"}))
    with pytest.raises(ValidationError, match=r"pages ride a form part"):
        AnswerPart(message="hi", pages=[FormPage(title="Details", elements=[FieldElement(kind="field", name="size")])])


def test_answer_part_bad_prefill_value_is_refused():
    # A prefill value that fails its property's schema is refused at the part, so a partly
    # filled form is never delivered — the same check the ask path's InteractionRequest runs.
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import FormData

    with pytest.raises(ValidationError, match=r"must be a string"):
        AnswerPart(message="tell us your size", schema=_part_form_schema(), data=FormData(values={"size": 42}))
    with pytest.raises(ValidationError, match=r"unknown property"):
        AnswerPart(message="tell us your size", schema=_part_form_schema(), data=FormData(values={"nope": "x"}))


def test_answer_part_field_set_is_the_notification_content_surface():
    # The mirror invariant, enforced MECHANICALLY: AnswerPart's field set IS ChannelNotification's
    # CONTENT surface — every notification field minus the per-delivery routing fields, which stay
    # on the single delivery and never ride a part — plus the text a stored part keeps for its
    # delivery. A field added to one model and not the other (or added to the routing set without a
    # decision here) fails this test instead of drifting silently.
    from tai42_contract.channels import ChannelNotification
    from tai42_contract.conversations import AnswerPart

    routing_fields = {"recipient", "sender_identity"}
    assert routing_fields <= set(ChannelNotification.model_fields)
    content_fields = set(ChannelNotification.model_fields) - routing_fields
    assert set(AnswerPart.model_fields) == content_fields | {"delivery_text"}


def test_a_part_with_a_delivery_text_is_no_plain_text_and_joins_by_its_message():
    from tai42_contract.conversations import AnswerPart, joined_answer_text

    part = AnswerPart(message="your code: LINK-********", delivery_text="your code: LINK-ABCD1234")
    assert not part.is_plain_text()
    assert joined_answer_text([part]) == "your code: LINK-********"


def test_a_part_with_no_delivery_text_dumps_without_the_key():
    from tai42_contract.conversations import AnswerPart

    assert "delivery_text" not in AnswerPart(message="hi").model_dump()
    assert "delivery_text" not in AnswerPart(message="hi").model_dump_json()
    kept = AnswerPart(message="LINK-********", delivery_text="LINK-ABCD1234")
    assert AnswerPart.model_validate(kept.model_dump()) == kept


# -- ConversationAnswer.parts (ordered multi-message) ---------------------------


def _parts(*messages: str):
    from tai42_contract.conversations import AnswerPart

    return [AnswerPart(message=m) for m in messages]


def _media_part():
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions.models import MediaItem, MediaKind

    return AnswerPart(media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/c.png")])


def test_conversation_answer_single_message_carries_no_parts():
    from tai42_contract.conversations import ConversationAnswer

    answer = ConversationAnswer(message_id="m-1", thread_id="t", status="answered", answer="just one")
    # A single-message answer carries parts=None; a whole-text consumer reads ``answer``.
    assert answer.parts is None


def test_conversation_answer_parts_join_to_the_answer():
    from tai42_contract.conversations import ConversationAnswer

    answer = ConversationAnswer(
        message_id="m-1",
        thread_id="t",
        status="answered",
        answer="one\n\ntwo\n\nthree",
        parts=_parts("one", "two", "three"),
    )
    # Order-significant parts, and ``answer`` is exactly the blank-line join of the part
    # messages, the whole text a whole-text consumer reads.
    assert answer.parts is not None
    assert [p.message for p in answer.parts] == ["one", "two", "three"]
    assert answer.answer == "one\n\ntwo\n\nthree"


def test_conversation_answer_parts_must_join_to_the_answer():
    from tai42_contract.conversations import ConversationAnswer

    with pytest.raises(ValidationError, match=r"answer must equal the non-blank part messages joined"):
        ConversationAnswer(
            message_id="m-1", thread_id="t", status="answered", answer="one\n\ntwo", parts=_parts("one", "different")
        )


def test_conversation_answer_parts_reject_an_empty_list():
    from tai42_contract.conversations import ConversationAnswer

    with pytest.raises(ValidationError, match=r"parts must be a non-empty list"):
        ConversationAnswer(message_id="m-1", thread_id="t", status="answered", answer="x", parts=[])


def test_conversation_answer_silent_carries_no_parts():
    from tai42_contract.conversations import ConversationAnswer

    with pytest.raises(ValidationError, match=r"silent answer carries no parts"):
        ConversationAnswer(message_id="m-1", thread_id="t", status="silent", parts=_parts("one", "two"))


def test_conversation_answer_all_media_answer_is_empty_string():
    # Every part media-only: the joined text is "" and that is admissible BECAUSE parts carry
    # the content. A media-only part contributes nothing to ``answer``.
    from tai42_contract.conversations import ConversationAnswer

    answer = ConversationAnswer(
        message_id="m-1", thread_id="t", status="answered", answer="", parts=[_media_part(), _media_part()]
    )
    assert answer.answer == ""
    assert answer.parts is not None
    assert len(answer.parts) == 2


def test_conversation_answer_mixed_media_only_joins_only_text_parts():
    # [text, media-only, text]: the media-only part drops out of the joined answer.
    from tai42_contract.conversations import ConversationAnswer

    answer = ConversationAnswer(
        message_id="m-1",
        thread_id="t",
        status="answered",
        answer="one\n\ntwo",
        parts=[*_parts("one"), _media_part(), *_parts("two")],
    )
    assert answer.answer == "one\n\ntwo"
    assert answer.parts is not None
    assert len(answer.parts) == 3


def test_conversation_answer_blank_answer_without_parts_is_refused():
    from tai42_contract.conversations import ConversationAnswer

    with pytest.raises(ValidationError, match=r"blank text must carry media-only parts"):
        ConversationAnswer(message_id="m-1", thread_id="t", status="answered", answer="")


def test_answer_part_carries_a_form_tag_on_a_form_part():
    from tai42_contract.conversations import AnswerPart

    part = AnswerPart(message="tell us your size", schema=_part_form_schema(), form_tag="ref-42")
    assert part.form_tag == "ref-42"
    assert AnswerPart(message="hi", schema=_part_form_schema()).form_tag is None


def test_answer_part_form_tag_rides_a_form_part_only():
    from pydantic import ValidationError

    from tai42_contract.conversations import AnswerPart

    with pytest.raises(ValidationError, match=r"form_tag rides a form part"):
        AnswerPart(message="hi", form_tag="ref-42")


def test_answer_part_form_tag_is_bounded():
    from pydantic import ValidationError

    from tai42_contract.conversations import AnswerPart

    with pytest.raises(ValidationError, match=r"form_tag must be 1 to"):
        AnswerPart(message="hi", schema=_part_form_schema(), form_tag="has:colon")


def test_answer_part_carries_a_wording_form_chapter_on_a_form_part():
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions import Wording

    part = AnswerPart(
        message="tell us about you",
        schema=_part_form_schema(),
        wording=Wording.model_validate({"form": {"open": "Fill it in", "cancel": "Never mind", "back": "Go back"}}),
    )
    assert part.wording is not None
    assert part.wording.form is not None
    assert part.wording.form.back == "Go back"


def test_answer_part_wording_form_chapter_rides_a_form_part_only():
    from pydantic import ValidationError

    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions import Wording

    # A part with no form surface draws nothing for the form chapter.
    with pytest.raises(
        ValidationError, match=r"a notification with no choice or form surface draws no wording.form.open"
    ):
        AnswerPart(message="hi", wording=Wording.model_validate({"form": {"open": "Go"}}))


def test_answer_part_carries_a_wording_choice_label_beside_its_options():
    from tai42_contract.channels import ReplyOption
    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions import Wording

    part = AnswerPart(
        message="pick one",
        options=[ReplyOption(text="Item A")],
        wording=Wording.model_validate({"choice": {"label": "Open the list"}}),
    )
    assert part.wording is not None
    assert part.wording.choice is not None
    assert part.wording.choice.label == "Open the list"


def test_answer_part_wording_choice_requires_a_choice_surface():
    from pydantic import ValidationError

    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions import Wording

    with pytest.raises(
        ValidationError, match=r"a notification with no choice or form surface draws no wording.choice.label"
    ):
        AnswerPart(message="hi", wording=Wording.model_validate({"choice": {"label": "Open the list"}}))
    with pytest.raises(ValidationError, match=r"notify:form draws no wording.choice.label"):
        AnswerPart(
            message="hi",
            schema=_part_form_schema(),
            wording=Wording.model_validate({"choice": {"label": "Open the list"}}),
        )


def test_answer_part_wording_form_fields_cross_checked_against_schema():
    from pydantic import ValidationError

    from tai42_contract.conversations import AnswerPart
    from tai42_contract.interactions import Wording

    # ``size`` is a plain string with no enum and no per-send options, so it draws no choice list.
    with pytest.raises(ValidationError, match=r"wording.form.fields names 'size', which draws no choice list"):
        AnswerPart(
            message="tell us about you",
            schema=_part_form_schema(),
            wording=Wording.model_validate({"form": {"fields": {"size": {"choice_label": "Pick"}}}}),
        )


def test_answer_part_plain_text_is_unaffected_by_the_new_fields():
    # A plain-text part cannot carry the new chrome (form chrome needs a schema, a choice label
    # needs a choice surface), so ``is_plain_text`` stays true for a bare-message part.
    from tai42_contract.conversations import AnswerPart

    assert AnswerPart(message="just text").is_plain_text() is True


_PROTO_REFUSAL = (
    "form schema property '__proto__' is not an allowed name: JavaScript reads it as an object's prototype, "
    "so a form drawn in a browser cannot keep a field by that name"
)


def test_answer_part_refuses_a_form_property_named_proto():
    import re

    from tai42_contract.conversations import AnswerPart

    schema = {"type": "object", "properties": {"__proto__": {"type": "string"}, "name": {"type": "string"}}}
    with pytest.raises(ValidationError, match=re.escape(_PROTO_REFUSAL)):
        AnswerPart(message="hi", schema=schema)


@pytest.mark.parametrize(
    ("prop", "message"),
    [
        ({"type": "string", "format": "date", "rangeStart": "ghost"}, "rangeStart names undeclared property 'ghost'"),
        ({"type": "string", "format": "date", "minDate": "soon"}, "minDate must be a YYYY-MM-DD date or today"),
        ({"type": "string", "timeOf": "end"}, "carries timeOf but is not a time property"),
    ],
)
def test_answer_part_and_notification_refuse_a_nonsensical_date_key(prop: dict[str, Any], message: str):
    from tai42_contract.channels import ChannelNotification
    from tai42_contract.conversations import AnswerPart

    schema = {"type": "object", "properties": {"end": prop}}
    with pytest.raises(ValidationError, match=message):
        AnswerPart(message="hi", schema=schema)
    with pytest.raises(ValidationError, match=message):
        ChannelNotification(message="hi", schema=schema)


def test_answer_part_refuses_a_time_on_another_page_than_its_date():
    from tai42_contract.conversations import AnswerPart

    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "end_time": {"type": "string", "format": "time", "timeOf": "end"},
        },
    }
    from tai42_contract.interactions.models import FieldElement, FormPage

    pages = [
        FormPage(
            title="Dates", elements=[FieldElement(kind="field", name="start"), FieldElement(kind="field", name="end")]
        ),
        FormPage(title="Late", elements=[FieldElement(kind="field", name="end_time")]),
    ]
    with pytest.raises(ValidationError, match="property 'end_time' is the time of 'end' and must sit on the same page"):
        AnswerPart(message="hi", schema=schema, pages=pages)


def test_answer_part_with_a_choice_control_and_no_list_is_refused():
    from tai42_contract.conversations import AnswerPart

    schema = {"type": "object", "properties": {"size": {"type": "string", "control": "dropdown"}}}
    with pytest.raises(ValidationError, match="property 'size' has control 'dropdown' and no choice list"):
        AnswerPart(message="hi", schema=schema)
    data = {"values": {}, "options": {"size": [{"value": "s"}]}}
    assert AnswerPart.model_validate({"message": "hi", "schema": schema, "data": data}).data is not None
