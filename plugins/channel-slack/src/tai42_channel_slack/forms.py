"""Schema → Block Kit mapping for ``answer_format == "form"`` questions.

* the outbound message blocks: the message's text and one button (:data:`FORM_OPEN_ACTION_ID`) whose
  ``value`` carries the interaction id and the caller's unavailable line;
* the fields view (:data:`FORM_SUBMIT_CALLBACK_ID`): one input block per property, interleaved with the
  display blocks of its page, drawn from the question's record and the view's own;
* the pieces every other view of the modal is made of.

Supported property subset (identical to the callback door's own form renderer, so
a modal answer validates there): ``string`` → ``plain_text_input``, except a
``string`` whose ``inputMode`` is ``email`` (or whose ``format`` is ``email``) → ``email_text_input`` or ``url`` →
``url_text_input`` (Slack's own text elements, which carry their built-in check),
while ``numeric``/``decimal``/``tel`` have no Slack keyboard hint and degrade to a
``plain_text_input`` (the value always arrives exactly as typed); ``string``
with an ``enum`` (or per-send ``options``) → ``radio_buttons`` at or below
:data:`~tai42_kit.interactions.RADIO_OPTION_THRESHOLD` choices (or under
``control: radio``), else (or under ``control: dropdown``) ``static_select``; ``string``+
``format: date`` → ``datepicker`` (Slack's picker draws NO min/max/disabled dates
and has NO range control, so a declared date bound or range is enforced on SUBMIT,
never drawn — the documented Slack degrade); ``string``+``format: time`` →
``timepicker`` ("HH:mm", 24-hour, no seconds); ``string``+``format: date-time`` →
``datetimepicker`` (it returns Unix seconds, written as the instant in the view's zone); an ``array`` of strings → a
``checkboxes`` group at or below the threshold, else (or under ``control: dropdown``) a
``multi_static_select``,
over the items' ``enum`` or per-send ``options`` (a free array with no choices is a
multiline ``plain_text_input``, one entry per line); ``boolean`` → ``radio_buttons``
(Yes/No → ``true``/``false``); ``integer``/``number`` → ``number_input`` (its inclusive
``minimum``/``maximum`` drawn as ``min_value``/``max_value``). Anything
else, or a value past a Slack cap, raises :class:`FormSchemaError` naming the
property — never a silently dropped or truncated field. A property schema's
``description`` renders as the input block's ``hint`` (the field's second line); a
blank/whitespace-only ``description`` is absent.

A field is drawn with the view record's value, its choices the view record's list for it (each option's
label shown, its value submitted, its optional ``description`` drawn as its second line) in place of the
schema's own. Every field is built, so a value or a list Slack cannot show is refused also where a
condition (``visibleWhen``) hides the field; a hidden field is then left out of the view. A field another
property's condition reads, or a reaction's ``field_changed`` names, carries ``dispatch_action``.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterator, Mapping
from typing import Any

from tai42_contract.interactions.models import declared_choices, has_choice_control
from tai42_kit.interactions import display_slot_text, drawing_order, element_drawing_order, hidden_fields

from tai42_channel_slack.blocks import MAX_BUTTON_TEXT_LEN, MAX_BUTTON_VALUE_LEN, authored_mrkdwn, text_section
from tai42_channel_slack.correlation import QuestionRecord, ViewRecord
from tai42_channel_slack.form_answer import field_block_id
from tai42_channel_slack.form_blocks import (
    FormSchemaError,
    apply_initial,
    field_boolean_words,
    field_element,
    form_properties,
    form_sections,
)
from tai42_channel_slack.image_source import is_loadable_image_url

__all__ = [
    "BACK_ACTION_ID",
    "FORM_OPEN_ACTION_ID",
    "FORM_SUBMIT_CALLBACK_ID",
    "build_message_blocks",
    "button_text",
    "carried",
    "decode_open_value",
    "display_blocks",
    "encode_open_value",
    "fields_view",
    "modal_view",
    "page_header",
    "shown_fields",
    "start_view",
    "validate_form_schema",
    "wording_chapter",
]

# The message button and the modal it opens.
FORM_OPEN_ACTION_ID = "tai42_form_open"
FORM_SUBMIT_CALLBACK_ID = "tai42_form_submit"
# The review page's button back to the fields.
BACK_ACTION_ID = "tai42_form_back"
_BUTTON_LABEL = "Fill form"
_MODAL_TITLE = "Please respond"
_SUBMIT_LABEL = "Submit"
_CLOSE_LABEL = "Cancel"

# Slack Block Kit caps: exceeding one is a loud error, never a truncation.
_MAX_MODAL_BLOCKS = 100
_MAX_LABEL_LEN = 2000
# An ``input`` block's optional ``hint`` plain_text cap — the surface a field's second line
# (the property schema's ``description``) renders on.
_MAX_HINT_LEN = 2000
# A ``header`` block's plain_text cap — the surface a form page's title (and a
# display heading) renders on.
_MAX_HEADER_LEN = 150
# The ``private_metadata`` string cap Slack enforces on a view.
_MAX_PRIVATE_METADATA_LEN = 3000
# A modal view's ``title``/``submit``/``close`` ``plain_text`` cap.
_MAX_MODAL_TEXT_LEN = 24

# A triggering text input dispatches its ``block_actions`` when the human presses
# enter (a select/radio/checkbox/datepicker dispatches on selection with no config).
_TEXT_DISPATCH_CONFIG = {"trigger_actions_on": ["on_enter_pressed"]}


def _required_set(schema: dict[str, Any]) -> set[str]:
    required = schema.get("required", [])
    if not isinstance(required, list):
        raise FormSchemaError("form schema 'required' must be a list when present")
    return {str(name) for name in required}


def _input_block(
    name: str,
    spec: Any,
    is_required: bool,
    value: Any = None,
    options: list[dict[str, Any]] | None = None,
    *,
    count: int = 0,
    dispatch: bool = False,
    words: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    # ``count`` is the field's write count, ``words`` its ``wording.form.fields`` entry.
    if not isinstance(spec, dict):
        raise FormSchemaError(f"form schema property {name!r} must be an object")
    label = str(spec.get("title") or name)
    if len(label) > _MAX_LABEL_LEN:
        raise FormSchemaError(f"form schema property {name!r} label exceeds {_MAX_LABEL_LEN} characters")
    choice_label = words.get("choice_label") if words is not None else None
    element = field_element(name, spec, options, choice_label, field_boolean_words(words))
    if value is not None:
        apply_initial(name, element, value)
    if dispatch and element["type"] in ("plain_text_input", "number_input", "email_text_input", "url_text_input"):
        # A text/number/email/url input dispatches on enter; a selection control dispatches on its own.
        element["dispatch_action_config"] = _TEXT_DISPATCH_CONFIG
    block: dict[str, Any] = {
        "type": "input",
        "block_id": field_block_id(name, count),
        "label": {"type": "plain_text", "text": label},
        "element": element,
    }
    hint = spec.get("description")
    if isinstance(hint, str) and hint.strip():
        # The field's second line: the property schema's ``description`` drawn as the input
        # block's ``hint``. A blank/whitespace-only description is absent (drawn as nothing),
        # the same rule the title takes; its content carries answer-relevant data, so a value
        # past Slack's hint cap is refused naming the property, never truncated or dropped.
        if len(hint) > _MAX_HINT_LEN:
            raise FormSchemaError(f"form schema property {name!r} hint exceeds {_MAX_HINT_LEN} characters")
        block["hint"] = {"type": "plain_text", "text": hint}
    if dispatch:
        # The change of a reaction/conditional trigger field emits a ``block_actions`` the
        # interactivity door routes to the reaction door / a conditional re-render.
        block["dispatch_action"] = True
    if not is_required:
        # Slack input blocks are required unless flagged optional.
        block["optional"] = True
    return block


def page_header(title: str) -> dict[str, Any]:
    """One form page's title as a Block Kit ``header``.

    A bold titled group, Slack's stand-in for a step (a modal has no native multi-step).
    """
    if len(title) > _MAX_HEADER_LEN:
        raise FormSchemaError(f"form page title {title!r} exceeds {_MAX_HEADER_LEN} characters")
    return {"type": "header", "text": {"type": "plain_text", "text": title}}


def _trigger_fields(properties: dict[str, Any], reactions: dict[str, Any] | None) -> set[str]:
    # The fields whose change must emit a ``block_actions``: a field another property's
    # ``visibleWhen`` depends on (so the modal re-renders the show/hide), and a reaction's
    # declared ``field_changed`` field (so the reaction door runs).
    triggers: set[str] = set()
    for prop in properties.values():
        if not isinstance(prop, dict):
            continue
        predicate = prop.get("visibleWhen")
        if isinstance(predicate, dict) and isinstance(predicate.get("field"), str):
            triggers.add(predicate["field"])
    if reactions:
        for field in reactions.get("field_changed") or []:
            triggers.add(str(field))
    return triggers


def _picture_blocks(element: Mapping[str, Any], slots: Mapping[str, Any]) -> list[dict[str, Any]]:
    # An image whose source is filled with nothing, or that has none, is drawn as its alt text. Slack loads
    # a picture only from an absolute http(s) url, so any other source is refused, never a broken picture.
    slot = element.get("slot")
    filled = slot in slots
    src = slots[str(slot)] if filled else element.get("src")
    alt = str(element.get("alt") or "")
    if not src:
        return form_sections(authored_mrkdwn(alt))
    if not is_loadable_image_url(str(src)):
        where = f"display slot {slot!r}" if filled else "static picture"
        raise FormSchemaError(
            f"form picture cannot be drawn on slack ({where}): its source is not an absolute http(s) url slack can load"
        )
    return [{"type": "image", "image_url": str(src), "alt_text": alt or " "}]


def display_blocks(element: Mapping[str, Any], slots: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One display element of a page: a heading as a ``header``, a body as sections, an image as its picture.

    An element whose slot ``slots`` fills takes that value. A text slot filled with ``""`` draws nothing; one
    holding ``None``, or not filled yet, draws the element's own text, nothing where it has none.
    """
    if element["kind"] == "image":
        return _picture_blocks(element, slots)
    slot = element.get("slot")
    value = None if slot is None else slots.get(slot)
    if value is None:
        value = element.get("text")
    if value is None or value == "":
        return []
    text = display_slot_text(value)
    if element["kind"] != "heading":
        return form_sections(authored_mrkdwn(text))
    if len(text) > _MAX_HEADER_LEN:
        raise FormSchemaError(f"form display heading exceeds {_MAX_HEADER_LEN} characters")
    return [{"type": "header", "text": {"type": "plain_text", "text": text}}]


def wording_chapter(question: QuestionRecord, chapter: str) -> dict[str, Any]:
    """The caller's words of one ``wording`` chapter, ``{}`` where the ask set none."""
    return (question.wording or {}).get(chapter) or {}


def start_view(question: QuestionRecord, *, view_id: str, workspace_id: str, time_zone: str | None) -> ViewRecord:
    """The record of a view as it opens: the question's own values, options and display, nothing written yet."""
    return ViewRecord(
        view_id=view_id,
        workspace_id=workspace_id,
        interaction_id=question.interaction_id,
        stage="fields",
        values=dict(question.values),
        options=dict(question.options),
        display=dict(question.display),
        lines=(),
        counts=dict.fromkeys(form_properties(question.schema), 0),
        time_zone=time_zone,
        paints=0,
    )


def _layout(question: QuestionRecord) -> list[tuple[str | None, list[dict[str, Any]]]]:
    # The pages the fields view draws, each its title and its elements in drawing order (each ``timeOf`` time
    # right after its date); a form with no pages is one page without a title.
    properties = form_properties(question.schema)
    if question.pages is None:
        return [(None, [{"kind": "field", "name": name} for name in drawing_order(list(properties), properties)])]
    return [
        (str(page["title"]), element_drawing_order(page["elements"], properties))
        for page in question.pages
        if page.get("kind") != "review"
    ]


def shown_fields(question: QuestionRecord, values: Mapping[str, Any]) -> list[str]:
    """The fields ``values`` show, in the order the fields view draws them."""
    hidden = hidden_fields(form_properties(question.schema), values)
    return [
        element["name"]
        for _title, elements in _layout(question)
        for element in elements
        if element["kind"] == "field" and element["name"] not in hidden
    ]


def _form_parts(question: QuestionRecord, view: ViewRecord) -> Iterator[tuple[str | None, list[dict[str, Any]]]]:
    # The form's blocks in drawing order: each field's, hidden or not, beside its name, a page's own beside ``None``.
    properties = form_properties(question.schema)
    required = _required_set(question.schema)
    triggers = _trigger_fields(properties, question.reactions)
    words = wording_chapter(question, "form").get("fields") or {}
    for title, elements in _layout(question):
        if title is not None:
            yield None, [page_header(title)]
        for element in elements:
            if element["kind"] != "field":
                yield None, display_blocks(element, view.display)
                continue
            name = element["name"]
            if name not in properties:
                raise FormSchemaError(f"form page names unknown property {name!r}")
            block = _input_block(
                name,
                properties[name],
                name in required,
                view.values.get(name),
                view.options.get(name),
                count=view.counts[name],
                dispatch=name in triggers,
                words=words.get(name),
            )
            yield name, [block]


def _line_blocks(view: ViewRecord, field: str | None) -> list[dict[str, Any]]:
    # The view's lines under ``field``, or those over the form.
    mark = "" if field is None else ":warning: "
    return [
        block
        for line in view.lines
        if line.field == field
        for block in form_sections(f"{mark}{authored_mrkdwn(line.text)}")
    ]


def _refuse_over_cap(blocks: int) -> None:
    if blocks > _MAX_MODAL_BLOCKS:
        raise FormSchemaError(f"form modal exceeds {_MAX_MODAL_BLOCKS} blocks")


def fields_view(question: QuestionRecord, view: ViewRecord) -> dict[str, Any]:
    """The form's fields as the view record holds them: the question, then each page's blocks.

    Each field is drawn under its write count's block id, the view's lines under their fields or over the
    form; a review page is not drawn. Raises :class:`FormSchemaError` on a part Slack cannot draw, one of a
    hidden field too.
    """
    hidden = hidden_fields(form_properties(question.schema), view.values)
    asked = form_sections(authored_mrkdwn(question.question))
    parts = list(_form_parts(question, view))
    # Counted with every field shown, so a form that opens can show any of its fields.
    _refuse_over_cap(len(asked) + sum(len(blocks) for _name, blocks in parts))
    drawn = [*asked, *_line_blocks(view, None)]
    for name, blocks in parts:
        if name in hidden:
            continue
        drawn += blocks
        if name is not None:
            drawn += _line_blocks(view, name)
    return modal_view(question, drawn, submits=True)


def _carry(what: str, cap: int, interaction_id: str, unavailable: str | None) -> str:
    # The text a button or a view brings back: the question's id, and the caller's line for when it is gone.
    # Written with its letters as they are, since Slack's cap counts characters.
    payload = {"id": interaction_id}
    if unavailable is not None:
        payload["unavailable"] = unavailable
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > cap:
        raise FormSchemaError(f"form {what} exceeds {cap} characters")
    return encoded


def carried(text: str) -> tuple[str, str | None]:
    """The interaction id and the caller's unavailable line a button's ``value`` or a view's metadata carries."""
    payload = json.loads(text)
    return payload["id"], payload.get("unavailable")


def encode_open_value(interaction_id: str, unavailable: str | None) -> str:
    """The open button's ``value``: the interaction id and the caller's ``status.unavailable`` line.

    Raises :class:`FormSchemaError` where the two pass Slack's cap.
    """
    return _carry("open button value", MAX_BUTTON_VALUE_LEN, interaction_id, unavailable)


def decode_open_value(value: str) -> tuple[str, str | None]:
    """The interaction id and the unavailable line of an open button's ``value``."""
    return carried(value)


def _modal_text(role: str, label: str | None, default: str) -> dict[str, Any]:
    # The view's title, submit or close word: the caller's label, refused over Slack's cap, else the default.
    text = label if label is not None else default
    if len(text) > _MAX_MODAL_TEXT_LEN:
        raise FormSchemaError(f"form modal {role} {text!r} exceeds {_MAX_MODAL_TEXT_LEN} characters")
    return {"type": "plain_text", "text": text}


def _submit_label(question: QuestionRecord) -> str | None:
    # Every page is drawn in one modal with one ``submit``, so a paged form takes its last page's label; Slack
    # has no button for an earlier page's.
    if question.pages:
        return question.pages[-1].get("button_label")
    return wording_chapter(question, "form").get("submit")


def modal_view(question: QuestionRecord, blocks: list[dict[str, Any]], *, submits: bool) -> dict[str, Any]:
    """A view of the question's modal around ``blocks``, with the form's submit button where it ``submits``.

    Its title, submit and close words are the caller's, else the platform's; its ``private_metadata`` carries
    what a view outlives its records with. Raises :class:`FormSchemaError` on a word or a size past Slack's caps.
    """
    _refuse_over_cap(len(blocks))
    words = wording_chapter(question, "form")
    view: dict[str, Any] = {
        "type": "modal",
        "callback_id": FORM_SUBMIT_CALLBACK_ID,
        "private_metadata": _carry(
            "modal private_metadata",
            _MAX_PRIVATE_METADATA_LEN,
            question.interaction_id,
            wording_chapter(question, "status").get("unavailable"),
        ),
        "title": _modal_text("title", words.get("title"), _MODAL_TITLE),
        "close": _modal_text("close", words.get("cancel"), _CLOSE_LABEL),
        "blocks": blocks,
    }
    if submits:
        view["submit"] = _modal_text("submit", _submit_label(question), _SUBMIT_LABEL)
    return view


def validate_form_schema(schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
    """Enforce the ask-time-knowable Block Kit caps at ask-time.

    Raises :class:`FormSchemaError` naming the offending property or limit: the supported property subset, the
    label, hint and option caps, and the modal's block cap counted with every field shown. The per-send layout,
    option lists and words are not known here and are checked at delivery; a choice control the schema gives no
    choices is drawn with a stand-in choice whether or not ``option_fields`` names it.
    """
    required = _required_set(schema)
    properties = form_properties(schema)
    for name, prop in properties.items():
        # A list that comes with the send is not known here: one stand-in choice draws its field.
        sent_later = isinstance(prop, dict) and has_choice_control(prop) and declared_choices(prop) is None
        _input_block(name, prop, name in required, options=[{"value": name}] if sent_later else None)
    _refuse_over_cap(len(form_sections(authored_mrkdwn(question))) + len(properties))


def button_text(role: str, label: str) -> dict[str, Any]:
    """A button's word, refused over Slack's cap."""
    if len(label) > MAX_BUTTON_TEXT_LEN:
        raise FormSchemaError(f"form {role} button label {label!r} exceeds {MAX_BUTTON_TEXT_LEN} characters")
    return {"type": "plain_text", "text": label}


def build_message_blocks(
    question_text: str, interaction_id: str, open_label: str | None, unavailable: str | None
) -> list[dict[str, Any]]:
    """The ``chat.postMessage`` blocks: the message's text as sections, then the open-form button.

    ``question_text`` is the message's composed mrkdwn, its authors' texts already escaped. The button's text is
    the caller's ``open_label``, else "Fill form"; its ``value`` is :func:`encode_open_value`'s. Raises
    :class:`FormSchemaError` on a label or a value past Slack's caps.
    """
    button = {
        "type": "button",
        "action_id": FORM_OPEN_ACTION_ID,
        "value": encode_open_value(interaction_id, unavailable),
        "text": button_text("open", open_label if open_label is not None else _BUTTON_LABEL),
    }
    return [*text_section(question_text), {"type": "actions", "elements": [button]}]
