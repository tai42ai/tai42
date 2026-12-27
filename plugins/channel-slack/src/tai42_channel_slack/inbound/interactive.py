"""The Slack interactivity door — ``POST /interactive``.

Public and signature-authenticated over the exact raw FORM-ENCODED body (the JSON
rides the ``payload`` field). Handles Block Kit interactivity for ``form``
questions: a ``block_actions`` ``tai42_form_open`` click opens the modal
(``views.open`` with the payload's ``trigger_id``), an option tap resolves a
select/reply, and a ``view_submission`` for ``tai42_form_submit`` coerces the
state per the stored schema and forwards ``{"answer": <dict>}`` to the callback
door, rendering the modal's own ack.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import InboundAnswerOutcome, InboundBridge
from tai42_contract.interactions import (
    FieldChangedEvent,
    FormReactionError,
    FormShapeError,
    FormShapeKind,
    QuestionFormat,
    SubmittedEvent,
)
from tai42_kit.interactions import entered_form, offered_picks

from tai42_channel_slack.blocks import decode_reply_value, is_option_tap, is_reply_action
from tai42_channel_slack.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_slack.client import open_modal_view, update_modal_view, user_time_zone
from tai42_channel_slack.correlation import get_form_record, slack_form_correlation_store
from tai42_channel_slack.form_answer import extract_answer
from tai42_channel_slack.form_blocks import FIELD_ACTION_ID, FormSchemaError
from tai42_channel_slack.forms import (
    FORM_OPEN_ACTION_ID,
    FORM_SUBMIT_CALLBACK_ID,
    ModalMetadata,
    build_modal_view,
    decode_private_metadata,
    first_field_name,
    form_properties,
    is_declared_field,
)
from tai42_channel_slack.inbound.routing import bridge_message, recipient_channels, resolve_answer
from tai42_channel_slack.inbound.verification import InboundRejectedError, read_verified_body
from tai42_channel_slack.settings import slack_settings

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)

# The generic participant-facing line rendered inline in the modal on a retryable rejection
# (RETRY_KEPT). The channel OWNS this correction surface (owns_retry_notice=True, so the
# ladder sent no separate notice — no double-messaging); the door's specific field
# reason rides the interactions_answer_rejected operator event the ladder emitted.
_MODAL_RETRY_TEXT = "That answer wasn't accepted. Please check your entries and submit again."

# Shown in the modal when the question's form record is gone (TTL lapsed between
# the message and the submission, or the door reports the ticket terminally gone) and the
# caller set no ``status.unavailable`` line.
_FORM_EXPIRED_TEXT = "This question is no longer available; it has expired."

# Shown in the modal (as a banner on a re-render, or an inline error on submit) when a form
# reaction cannot be computed and the caller set no ``form.update_failed`` line — the
# participant's surface, paired with a loud operator log. Never a stale or silent value.
_REACTION_FAILURE_TEXT = "Sorry, this form could not be updated right now. Please try again."


@tai42_app.http.custom_route(
    "/interactive",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Slack interactivity door (Block Kit form modals, signature-authenticated)",
    tags=["channels"],
    response_model=None,
    no_body_reason="Slack interactivity webhook: vendor ack",
)
async def slack_interactive(request: Request) -> Response:
    """Receive a Slack interactivity POST, verify it, and act on it.

    Same transport auth as the events door: a bounded raw-body read, then the v0
    HMAC over those exact bytes (fail CLOSED; a missing signing secret a logged
    500). The body is ``application/x-www-form-urlencoded`` with the JSON in the
    ``payload`` field, and the signature covers that raw form body. A
    ``block_actions`` ``tai42_form_open`` opens the form modal; a
    ``view_submission`` for ``tai42_form_submit`` forwards the answer; every other
    payload is acked 200 and ignored (Slack needs a 2xx).
    """
    try:
        raw = await read_verified_body(request)
    except InboundRejectedError as rejected:
        return rejected.response

    payload = _parse_interactive_payload(raw)
    if payload is None:
        return JSONResponse({"error": "body must carry a JSON payload field"}, status_code=400)

    payload_type = payload.get("type")
    if payload_type == "block_actions":
        return await _handle_block_actions(payload)
    if payload_type == "view_submission":
        return await _handle_view_submission(payload)
    # A signed interactivity type we do not handle (shortcuts, other actions): ack
    # so Slack does not retry — matching the events door's unknown-type posture.
    return JSONResponse({"status": "ignored"})


def _parse_interactive_payload(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in the ``payload`` field of a form-encoded interactivity body.

    ``None`` for a body that carries no decodable JSON object.
    """
    try:
        fields = parse_qs(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    values = fields.get("payload")
    if not values:
        return None
    try:
        payload = json.loads(values[0])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _errors_response(block_id: str | None, text: str) -> JSONResponse:
    """A ``view_submission`` errors response pinning ``text`` under ``block_id``.

    Slack requires the id of a block present in the view; a submission that
    carried none is malformed and raised rather than silently closed.

    Slack documents no maximum length for an ``errors`` message string (unlike the
    ``plain_text`` caps elsewhere), so none is enforced here; ``text`` is already
    bounded by the contract's rejection-notice cap. This reply is synchronous, so a
    cap — had one existed — would have to hold at compose, never here.
    """
    if block_id is None:
        raise ValueError("view_submission carried no input block to report the error on")
    return JSONResponse({"response_action": "errors", "errors": {block_id: text}})


def _state_values(view: dict[str, Any]) -> dict[str, Any]:
    """The ``view.state.values`` map (block_id -> action -> value), or ``{}``."""
    state = view.get("state")
    values = state.get("values") if isinstance(state, dict) else None
    return values if isinstance(values, dict) else {}


def _form_wording(record: dict[str, Any]) -> dict[str, Any]:
    """The ``wording.form`` chapter off the stored form record, or ``{}`` when the ask set none.

    The modal's title/submit/close label, review line and per-field placeholders are read from it.
    """
    wording = record.get("wording")
    form = wording.get("form") if isinstance(wording, dict) else None
    return form if isinstance(form, dict) else {}


def _status_wording(record: dict[str, Any]) -> dict[str, Any]:
    """The ``wording.status`` chapter off the stored form record, or ``{}`` when the ask set none.

    Its ``unavailable`` line is the modal's error when the form's door no longer resolves.
    """
    wording = record.get("wording")
    status = wording.get("status") if isinstance(wording, dict) else None
    return status if isinstance(status, dict) else {}


def _update_failed_text(template: str | None, reason: str) -> str:
    """The line the modal shows when it could not update the form.

    ``template`` is the caller's ``form.update_failed`` (its optional ``{reason}`` token takes
    ``reason``, which is empty when the surface has no reaction-door reason); ``None`` draws the
    platform's :data:`_REACTION_FAILURE_TEXT`.
    """
    return template.replace("{reason}", reason) if template is not None else _REACTION_FAILURE_TEXT


def _rejected_template(record: dict[str, Any]) -> str | None:
    """The caller's ``wording.answer.rejected`` refusal sentence off the record, or ``None``.

    When set it is the modal's inline-error template (an optional ``{reason}`` token takes the
    door's reason); ``None`` means the surface draws its own generic correction line.
    """
    wording = record.get("wording")
    answer = wording.get("answer") if isinstance(wording, dict) else None
    rejected = answer.get("rejected") if isinstance(answer, dict) else None
    return rejected if isinstance(rejected, str) else None


def _field_has_block(schema: dict[str, Any], field: str | None) -> bool:
    """Whether the door-named ``field`` is a declared schema property.

    So its name is a valid modal block_id to pin the inline error under (else the
    caller falls back to the first field). A None/absent/nested field has no
    matching block.
    """
    return isinstance(field, str) and is_declared_field(schema, field)


async def _handle_block_actions(payload: dict[str, Any]) -> Response:
    """Route one ``block_actions`` click.

    A ``tai42_form_open`` click opens the form modal; an option tap that SUBMITS a reply —
    a ``tai42_select:<index>`` ask-path tap (select answer / suggested reply) or a
    ``tai42_reply:<index>`` notify-path reply tap — resolves the reply; every other action,
    including a ``tai42_link:<index>`` url-button tap (it opens a url and submits nothing),
    is acked-ignored.
    """
    actions = payload.get("actions")
    action = actions[0] if isinstance(actions, list) and actions and isinstance(actions[0], dict) else None
    if action is None:
        return JSONResponse({"status": "ignored"})
    action_id = action.get("action_id")
    if action_id == FORM_OPEN_ACTION_ID:
        return await _open_form_modal(payload, action)
    if action_id == FIELD_ACTION_ID:
        return await _handle_form_field_action(payload, action)
    if isinstance(action_id, str) and is_option_tap(action_id):
        return await _resolve_option_tap(payload, action)
    return JSONResponse({"status": "ignored"})


async def _resolve_option_tap(payload: dict[str, Any], action: dict[str, Any]) -> Response:
    """Resolve an option-button tap to its submit text (and any author-set reply id).

    An ask-path ``tai42_select:<index>`` tap carries the option text verbatim in ``value``;
    a notify-path ``tai42_reply:<index>`` tap carries a JSON envelope of the submit text and
    the author-set option id (decoded via :func:`decode_reply_value`), and that id rides the
    resolved turn as ``params.reply_id`` — the opaque channel enrichment the shared answer
    ladder threads BOTH ways (to the ask callback and, when bridged, onto the turn). The
    anchor message's ``ts`` (from the payload container) is the correlation key the same as
    an in-thread reply. The tap is gated by the SAME allowlist the typed-reply path applies
    (``_process_event``): a tap from an allowlisted channel resolves against a live
    select/suggested-reply ask through the shared ladder, or (a notify option / a
    correlation miss) enters the conversation as a visitor message; a tap from a channel
    outside the allowlist bridges directly, exactly as a typed message from that channel
    would, never touching a pending ask. A tap is a reply to the message holding the buttons, so
    every arm carries that anchor ``ts`` as the quoted message's id. A malformed tap (no value, no anchor) is
    acked-ignored, never a 5xx.
    """
    raw_value = action.get("value")
    if not isinstance(raw_value, str) or not raw_value:
        return JSONResponse({"status": "ignored"})
    action_id = action.get("action_id")
    if isinstance(action_id, str) and is_reply_action(action_id):
        value, reply_id = decode_reply_value(raw_value)
        params = {"reply_id": reply_id} if reply_id else None
    else:
        value, params = raw_value, None
    container = payload.get("container")
    message_ts = container.get("message_ts") if isinstance(container, dict) else None
    channel_obj = payload.get("channel")
    channel = channel_obj.get("id") if isinstance(channel_obj, dict) else None
    if not isinstance(channel, str) or not channel:
        channel = container.get("channel_id") if isinstance(container, dict) else None
    if not isinstance(message_ts, str) or not message_ts or not isinstance(channel, str) or not channel:
        return JSONResponse({"status": "ignored"})
    # A tap has no Events ``event_id``; the per-tap ``action_ts`` (else the anchor ts)
    # is the conversation-seam dedupe key for a bridged (notify-option) turn.
    action_ts = action.get("action_ts")
    dedupe_id = action_ts if isinstance(action_ts, str) and action_ts else message_ts
    settings = slack_settings()
    if channel not in recipient_channels(settings):
        # Defense-in-depth, mirroring the typed-reply gate: a tap from a non-allowlisted
        # channel is not an answer to any ask — it bridges exactly as a typed message
        # from that channel would (carrying any reply id as enrichment params).
        return await bridge_message(
            settings.bot_user_id,
            channel,
            value,
            dedupe_id,
            medium_message_id=None,
            reply_to_medium_message_id=message_ts,
            params=params,
        )
    return await resolve_answer(
        message_ts,
        value,
        settings.bot_user_id,
        channel,
        dedupe_id,
        medium_message_id=None,
        reply_to_medium_message_id=message_ts,
        params=params,
    )


async def _modal_time_zone(payload: dict[str, Any], record: dict[str, Any]) -> str | None:
    """The zone the opened modal writes dates and times in: the person's own, else the question's.

    Slack names no zone with an answer, so the person's is read from their account, and only for a
    form that asks for a moment.
    """
    asked = record.get("time_zone")
    specs = form_properties(record["schema"]).values()
    if not any(isinstance(spec, dict) and spec.get("format") == "date-time" for spec in specs):
        return asked
    return await user_time_zone(payload["user"]["id"]) or asked


async def _open_form_modal(payload: dict[str, Any], action: dict[str, Any]) -> Response:
    """Open the form modal for a ``tai42_form_open`` click.

    A missing/expired form record (the button outlived its question) is acked-ignored
    — there is nothing to open. A live record opens the modal inline with the payload's
    short-lived ``trigger_id``, its dates and times in the zone :func:`_modal_time_zone` gives; a
    failed ``views.open`` surfaces as a loud 500.
    """
    interaction_id = action.get("value")
    if not isinstance(interaction_id, str) or not interaction_id:
        raise ValueError("tai42_form_open action carried no interaction id")
    record = await get_form_record(interaction_id)
    if record is None:
        logger.info("slack interactive: form record %s missing or expired; nothing to open", interaction_id)
        return JSONResponse({"status": "ignored"})
    trigger_id = payload.get("trigger_id")
    if not isinstance(trigger_id, str) or not trigger_id:
        raise ValueError("block_actions payload carried no trigger_id")
    # The per-send prefill/choices, step layout (display/review) and reaction triggers reserved
    # at delivery are what this modal renders; absent (a plain ask) render the plain modal. The
    # caller's form chrome (title, submit, close, review line, per-field placeholders) rides the
    # record's ``wording`` too — read off it here so the opened modal shows the caller's words,
    # never the platform default when one was set.
    data = record.get("data") or {}
    view = build_modal_view(
        interaction_id,
        record["question"],
        record["schema"],
        data.get("values"),
        data.get("options"),
        record.get("pages"),
        reactions=record.get("reactions"),
        form_wording=_form_wording(record),
        status_unavailable=_status_wording(record).get("unavailable"),
        time_zone=await _modal_time_zone(payload, record),
    )
    await open_modal_view(trigger_id, view)
    return JSONResponse({"status": "opened"})


def _normalize_options(option_list: list[Any]) -> list[dict[str, Any]]:
    """A reaction's replaced choice list as the ``{value, label?, description?}`` shape the modal renders from.

    The option's second line (``description``) is kept when it is a non-blank string — a blank
    one counts as absent — so the re-render draws it through the same option builder (and the
    same loud length cap) as the first render.
    """
    normalized: list[dict[str, Any]] = []
    for option in option_list:
        entry: dict[str, Any] = {"value": option["value"]}
        if option.get("label"):
            entry["label"] = option["label"]
        description = option.get("description")
        if isinstance(description, str) and description.strip():
            entry["description"] = description
        normalized.append(entry)
    return normalized


def _with_update_values(base: dict[str, Any], values_update: dict[str, Any]) -> dict[str, Any]:
    """``base`` with a reaction's ``values`` laid over it: a ``None`` value removes its field, any other sets it."""
    merged = {**base, **values_update}
    return {name: value for name, value in merged.items() if value is not None}


def _fold_update_lists(
    update: dict[str, Any],
    merged_options: dict[str, Any],
    meta_options: dict[str, Any],
    merged_display: dict[str, Any],
    meta_display: dict[str, Any],
) -> None:
    """Fold a reaction update's replaced option lists and filled display slots into the modal state.

    Each lands in both the render map and its ``private_metadata`` carrier, so it survives the
    next re-render.
    """
    for name, option_list in (update.get("options") or {}).items():
        normalized = _normalize_options(option_list)
        merged_options[name] = normalized
        meta_options[name] = normalized
    for slot, value in (update.get("display") or {}).items():
        merged_display[slot] = value
        meta_display[slot] = value


def _form_modal(
    interaction_id: str,
    record: dict[str, Any],
    values: dict[str, Any],
    merged_options: dict[str, Any],
    meta_options: dict[str, Any],
    merged_display: dict[str, Any],
    meta_display: dict[str, Any],
    field_errors: dict[str, Any],
    time_zone: str | None,
) -> dict[str, Any]:
    """The open form modal redrawn from its record and its accumulated reaction state.

    ``values`` are the entries to draw, ``field_errors`` the per-field lines under them,
    ``time_zone`` the zone their dates and times are written in. Raises
    :class:`FormSchemaError` for a state Slack cannot draw.
    """
    return build_modal_view(
        interaction_id,
        record["question"],
        record["schema"],
        values,
        merged_options,
        record.get("pages"),
        reactions=record.get("reactions"),
        display_values=merged_display,
        field_errors=field_errors,
        metadata_options=meta_options or None,
        metadata_display=meta_display or None,
        form_wording=_form_wording(record),
        status_unavailable=_status_wording(record).get("unavailable"),
        time_zone=time_zone,
    )


def _answer_question(record: dict[str, Any]) -> QuestionFormat:
    """The FORM question the answer door checks this form's answer against, built from its record."""
    data = record.get("data")
    return tai42_app.interactions.question_format(
        "form",
        schema=record["schema"],
        data=data or None,
        pages=record.get("pages"),
        reactions=record.get("reactions"),
        time_zone=record.get("time_zone"),
    )


def _shape_sentence(record: dict[str, Any], error: FormShapeError) -> str:
    """The sentence a field's shape error shows: the caller's ``required``/``invalid`` word, else the platform's."""
    words = (_form_wording(record).get("fields") or {}).get(error.field)
    member = "required" if error.kind is FormShapeKind.REQUIRED else "invalid"
    own = words.get(member) if isinstance(words, dict) else None
    return own if isinstance(own, str) and own else error.message


async def _run_field_reaction(
    interaction_id: str,
    field: str,
    entered: dict[str, Any],
    merged_options: dict[str, Any],
    meta_options: dict[str, Any],
    merged_display: dict[str, Any],
    meta_display: dict[str, Any],
    update_failed: str | None,
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Run the consumer's reaction for a changed field through the ONE reaction chokepoint.

    Calls ``tai42_app.interactions.react`` with the values filled so far and folds its validated
    update into the re-render: ``values`` are returned to overlay the render values
    (:func:`_with_update_values`, a ``None`` value clearing its field); replaced
    option lists and filled display slots accumulate into both the render maps and the metadata
    carriers (so they survive the next re-render); per-field ``errors`` come back to render as
    context lines. A handler failure surfaces LOUDLY — a logged exception plus a banner notice —
    never a stale or silent value; the banner is the caller's ``update_failed`` template (a
    :class:`FormReactionError`'s ``reason`` fills its ``{reason}``, any other failure leaves it
    empty), else the platform line. Returns ``(values_update, field_errors, banner)``. ``entered``
    (the values passed to the handler) is never mutated.
    """
    try:
        update = await tai42_app.interactions.react(interaction_id, FieldChangedEvent(field=field), entered)
    except FormReactionError as exc:
        logger.exception("slack interactive: reaction for form %s field %r failed", interaction_id, field)
        return {}, {}, _update_failed_text(update_failed, exc.reason)
    except Exception:
        logger.exception("slack interactive: reaction for form %s field %r failed", interaction_id, field)
        return {}, {}, _update_failed_text(update_failed, "")
    update = update or {}
    _fold_update_lists(update, merged_options, meta_options, merged_display, meta_display)
    return update.get("values") or {}, update.get("errors") or {}, None


async def _handle_form_field_action(payload: dict[str, Any], action: dict[str, Any]) -> Response:
    """Re-render an open form modal on a reacting/conditional field change via ``views.update``.

    The changed field's block carried ``dispatch_action`` because it is a reaction trigger
    and/or a field another property's ``visibleWhen`` depends on.
    The current entries ride the payload's ``view.state.values``; the reserved record carries the
    schema/pages/options/reactions, and the accumulated reaction state rides ``private_metadata``.
    When the field triggers a consumer reaction, its update is folded in (values/options/errors/
    display); the conditional show/hide is re-evaluated here (platform logic, never a consumer
    call) because the rebuilt blocks hide the fields their predicate hides for the new values.
    An entered pick a replaced choice list no longer offers is dropped before the reaction's own
    values are laid on (:func:`~tai42_kit.interactions.offered_picks`). A view the plugin did not
    stamp, or whose record lapsed, is acked without a re-render. A reaction update the modal cannot draw (a value
    past a Slack cap, or outside its own choice list) is handled as a failing reaction: a logged
    exception and the failure banner over the pre-reaction modal.
    """
    view = payload.get("view")
    if not isinstance(view, dict):
        return JSONResponse({"status": "ignored"})
    try:
        metadata = decode_private_metadata(view.get("private_metadata"))
    except ValueError:
        # A field dispatch from a view this plugin did not stamp: nothing to re-render.
        return JSONResponse({"status": "ignored"})
    interaction_id, meta_options, meta_display = metadata.interaction_id, metadata.options, metadata.display
    record = await get_form_record(interaction_id)
    if record is None:
        logger.info("slack interactive: form record %s missing or expired; no re-render", interaction_id)
        return JSONResponse({"status": "ignored"})
    view_id = view.get("id")
    if not isinstance(view_id, str) or not view_id:
        raise ValueError("block_actions view carried no id")
    view_hash = view.get("hash")
    schema = record["schema"]
    entered = extract_answer(schema, _state_values(view), metadata.time_zone)
    base_options = (record.get("data") or {}).get("options") or {}
    reactions = record.get("reactions")
    merged_options: dict[str, Any] = {**base_options, **meta_options}
    merged_display: dict[str, Any] = dict(meta_display)
    field_errors: dict[str, Any] = {}
    banner: str | None = None
    values_update: dict[str, Any] = {}
    update_failed = _form_wording(record).get("update_failed")
    changed = action.get("block_id")
    reacted = bool(reactions) and isinstance(changed, str) and changed in (reactions.get("field_changed") or [])
    # The pre-reaction state, kept so an update the modal cannot draw falls back to it.
    before = (dict(merged_options), dict(meta_options), dict(merged_display), dict(meta_display))
    if reacted:
        values_update, field_errors, banner = await _run_field_reaction(
            interaction_id,
            str(changed),
            entered,
            merged_options,
            meta_options,
            merged_display,
            meta_display,
            update_failed,
        )

    def render() -> dict[str, Any]:
        values = _with_update_values(offered_picks(entered, merged_options), values_update)
        return _form_modal(
            interaction_id,
            record,
            values,
            merged_options,
            meta_options,
            merged_display,
            meta_display,
            field_errors,
            metadata.time_zone,
        )

    try:
        view_out = render()
    except FormSchemaError:
        if not reacted:
            raise
        # The reaction returned something Slack cannot draw: the same loud path as a failing
        # handler — a logged exception and the banner over the pre-reaction modal. This is the
        # channel's own refusal, not the reaction door's reason, so the caller's ``{reason}`` is
        # empty.
        logger.exception(
            "slack interactive: reaction for form %s field %r returned an update the modal cannot draw",
            interaction_id,
            changed,
        )
        merged_options, meta_options, merged_display, meta_display = before
        values_update, field_errors, banner = {}, {}, _update_failed_text(update_failed, "")
        view_out = render()
    if banner is not None:
        view_out["blocks"].insert(1, {"type": "section", "text": {"type": "mrkdwn", "text": banner}})
    await update_modal_view(view_id, view_hash if isinstance(view_hash, str) else None, view_out)
    return JSONResponse({"status": "updated"})


def _submitted_errors_response(schema: dict[str, Any], errors: dict[str, Any], first_block: str) -> JSONResponse:
    """A ``view_submission`` errors response pinning each reaction error under its field's block.

    A declared field pins under its own block_id; an error naming an unknown field falls back to
    the first field (as a door-side rejection does), so no reaction error is ever silently dropped.
    """
    pinned: dict[str, str] = {}
    for field, message in errors.items():
        block = field if is_declared_field(schema, field) else first_block
        pinned[block] = str(message)
    return JSONResponse({"response_action": "errors", "errors": pinned})


async def _run_submitted_reaction(
    record: dict[str, Any],
    metadata: ModalMetadata,
    answer: dict[str, Any],
    first_block: str,
) -> JSONResponse | None:
    """Run the consumer's ``submitted`` check through the ONE reaction chokepoint.

    Returns a ``response_action: "errors"`` response (keeping the modal open) when the check
    reports per-field errors or itself fails — a handler failure surfaces LOUDLY as an inline
    error plus a logged exception, never a silently accepted answer; the inline error is the
    caller's ``update_failed`` template (a :class:`FormReactionError`'s ``reason`` fills its
    ``{reason}``, any other failure leaves it empty), else the platform line.

    A clean check that replaces lists or sets values is folded into ``answer`` as the field-change
    door folds one: a pick a replaced list no longer offers is dropped
    (:func:`~tai42_kit.interactions.offered_picks`), then the update's values are laid on. The folded
    answer is checked again with the answer door's own shape check; a broken shape keeps the modal
    open, redrawn (``response_action: "update"``) with the new lists and each failing field's
    sentence under it (:func:`_shape_sentence`). An update the modal cannot draw there takes the
    failure line as the inline error. Returns ``None`` when the answer may be forwarded.
    """
    interaction_id = metadata.interaction_id
    schema = record["schema"]
    update_failed = _form_wording(record).get("update_failed")
    try:
        update = await tai42_app.interactions.react(interaction_id, SubmittedEvent(), answer)
    except FormReactionError as exc:
        logger.exception("slack interactive: submitted reaction for form %s failed", interaction_id)
        return _errors_response(first_block, _update_failed_text(update_failed, exc.reason))
    except Exception:
        logger.exception("slack interactive: submitted reaction for form %s failed", interaction_id)
        return _errors_response(first_block, _update_failed_text(update_failed, ""))
    update = update or {}
    errors = update.get("errors") or {}
    if errors:
        return _submitted_errors_response(schema, errors, first_block)
    values_update = update.get("values") or {}
    if not values_update and not update.get("options"):
        return None
    meta_options, meta_display = dict(metadata.options), dict(metadata.display)
    merged_options: dict[str, Any] = {**((record.get("data") or {}).get("options") or {}), **meta_options}
    merged_display: dict[str, Any] = dict(meta_display)
    _fold_update_lists(update, merged_options, meta_options, merged_display, meta_display)
    folded = _with_update_values(offered_picks(answer, merged_options), values_update)
    shape_errors = tai42_app.interactions.form_shape_errors(_answer_question(record), folded)
    if shape_errors:
        field_errors = {error.field: _shape_sentence(record, error) for error in shape_errors}
        try:
            view = _form_modal(
                interaction_id,
                record,
                folded,
                merged_options,
                meta_options,
                merged_display,
                meta_display,
                field_errors,
                metadata.time_zone,
            )
        except FormSchemaError:
            logger.exception(
                "slack interactive: submitted reaction for form %s returned an update the modal cannot draw",
                interaction_id,
            )
            return _errors_response(first_block, _update_failed_text(update_failed, ""))
        return JSONResponse({"response_action": "update", "view": view})
    answer.clear()
    answer.update(folded)
    return None


async def _handle_view_submission(payload: dict[str, Any]) -> Response:
    """Resolve one ``tai42_form_submit`` submission against its pending ask via the ONE shared ladder.

    Renders the modal's own ack. The interaction id rides in ``private_metadata`` and IS the correlation key. A gone
    form record shows the expired notice (the caller's ``status.unavailable`` carried in
    ``private_metadata`` when set, else the platform line). Otherwise the state is coerced per the stored
    schema and handed to the ladder as ``{"answer": <dict>}`` with
    ``owns_retry_notice=True`` — a completed modal has no re-reply surface, so the
    channel OWNS the participant correction (the ladder sends no separate notice, avoiding a
    double message) and renders it as the modal's inline Block-Kit error on RETRY_KEPT
    (the modal stays open). Outcome -> modal ack: FORWARDED closes the modal (the ladder
    released the record); BRIDGED_KEPT also closes it (the reply was bridged as a fresh
    turn and the ask stays parked — no expired notice, which would be a lie); RETRY_KEPT
    shows the inline error under the first field (record kept); NO_CORRELATION / BRIDGED
    (the ask is gone — the ladder released it and, on a 404, bridged the submission so it
    is never lost) show the expired notice (the record's ``status.unavailable`` when set); an
    AnswerForwardError (5xx) propagates (loud 500, record kept).
    """
    view = payload.get("view")
    if not isinstance(view, dict) or view.get("callback_id") != FORM_SUBMIT_CALLBACK_ID:
        return JSONResponse({"status": "ignored"})
    metadata = decode_private_metadata(view.get("private_metadata"))
    interaction_id = metadata.interaction_id
    state_values = _state_values(view)
    record = await get_form_record(interaction_id)
    if record is None:
        # The record is gone, so the caller's ``status.unavailable`` comes from the view's own
        # carrier, stamped at every build.
        return _errors_response(next(iter(state_values), None), metadata.unavailable or _FORM_EXPIRED_TEXT)

    schema = record["schema"]
    answer = extract_answer(schema, state_values, metadata.time_zone)
    first_block = first_field_name(schema)

    reactions = record.get("reactions")
    if reactions and reactions.get("submitted"):
        # The consumer's final check runs on submit (it owns membership for any reaction-fed
        # choice list). Its per-field errors keep the modal open as inline errors; a clean
        # check may replace lists or finalize values before the answer is forwarded.
        submitted = await _run_submitted_reaction(record, metadata, answer, first_block)
        if submitted is not None:
            return submitted

    user = payload.get("user")
    user_id = user.get("id") if isinstance(user, dict) and isinstance(user.get("id"), str) else None
    our_identity = slack_settings().bot_user_id
    raw_view_id = view.get("id")
    view_id = raw_view_id if isinstance(raw_view_id, str) and raw_view_id else interaction_id
    result = await tai42_app.channels.handle_inbound_answer(
        channel_id="slack",
        correlation_key=interaction_id,
        answer=answer,
        store=slack_form_correlation_store,
        bridge=InboundBridge(
            channel_id="slack",
            # The submitting user is the participant; the bot is the operator identity a
            # bridged (gone-ask) submission answers from. Both are addresses only.
            our_identity=our_identity or "",
            client_address=user_id or interaction_id,
            cap_key=user_id or interaction_id,
            provider_message_id=view_id,
            # A modal submission is no message on the medium, so nothing can quote it, and a
            # ``view_submission`` names a view, not a message, so it quotes none.
            medium_message_id=None,
            reply_to_medium_message_id=None,
            bridge_text=entered_form(answer, schema, metadata.time_zone).text,
            owns_retry_notice=True,
        ),
    )
    if result.outcome is InboundAnswerOutcome.FORWARDED:
        # An empty body closes the modal.
        return JSONResponse({})
    if result.outcome is InboundAnswerOutcome.BRIDGED_KEPT:
        # A bridge-policy ask KEPT the correlation (still parked) and bridged this
        # submission as a fresh turn — a digression, not the answer, carrying no participant
        # notice. Closing the modal with an empty body is the accurate ack: the reply was
        # consumed as a turn (the turn replies in-thread) and the parked ask stays
        # answerable via its original message. The expired notice would be a lie — the ask
        # is not gone.
        logger.info("slack interactive: form %s reply bridged as a fresh turn; ask kept parked", interaction_id)
        return JSONResponse({})
    if result.outcome is InboundAnswerOutcome.RETRY_KEPT:
        # The channel owns the correction: the modal stays open with an inline error. The caller's
        # ``wording.answer.rejected`` sentence (its optional ``{reason}`` token taking the door's
        # reason, empty when the door gave none) carries it when set, else the door's own reason,
        # else the generic line — pinned under the door-named field's block when it is a declared
        # schema property, else the first.
        logger.warning("slack interactive: door rejected form %s (retry-in-place); record kept", interaction_id)
        template = _rejected_template(record)
        if template is not None:
            error_text = template.replace("{reason}", result.retry_reason or "")
        else:
            error_text = result.retry_reason or _MODAL_RETRY_TEXT
        block = result.retry_field if _field_has_block(schema, result.retry_field) else first_block
        return _errors_response(block, error_text)
    # NO_CORRELATION / BRIDGED: the ask is gone. The ladder released the record (and, on
    # a 404, bridged the submission); tell the participant the question is closed, in the caller's
    # ``status.unavailable`` line when set.
    logger.warning(
        "slack interactive: form %s ask is gone (%s); showing the expired notice", interaction_id, result.outcome
    )
    return _errors_response(first_block, _status_wording(record).get("unavailable") or _FORM_EXPIRED_TEXT)
