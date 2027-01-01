"""The ONE mid-form reaction chokepoint every reaction door reaches.

A reacting form names a ``reaction_tool`` on its durable request and declares, in
``format_payload["reactions"]``, which events fire it (a field changed, a page advanced, the
form submitted). While the form is open a channel (or the in-app surface) routes one of those
events, with the values filled so far, to :func:`react` — the single seam that:

* asserts the interaction is OPEN (a reacting FORM still pending) — raising otherwise;
* type-validates the partial values against the stored schema's property types, reusing the
  answer path's own schema caps (``schema_mismatch``), never a reinvented check — a value's
  declared shape is checked by the surface before a reaction and by the answer door after submit;
* runs the asker's ``reaction_tool`` through ``run_tool`` as the park's run, inside its
  ``continuation`` frame (the stored identity rebound, the captured context under the
  ``continuation`` door), as a bounded run of ONE deadline set here: it is cut a little ahead of
  the deadline, so its own failure handling runs, and a handler that raises or times out surfaces
  LOUDLY — never a stale or silent value;
* validates the returned FORM UPDATE against the form's own schema (values/errors only for
  declared fields, a ``null`` value clearing its field, options only for option-bearing fields,
  adding choices to the list a field was sent with only where ``choices`` names it, display
  only for declared slots);
* tells a failed handler or a refused update once per window as a platform event
  (:func:`~tai42_skeleton.interactions.reaction_failed.tell_reaction_failed`);
* returns the update, STATELESS: it never records an answer, resolves the interaction, or
  rewrites the stored request. The half-filled form's state lives in the channel until submit.

Every reaction transport (the channel callback sibling door, the authenticated in-app door)
calls this one function, so the open-check, the deadline, and the update validation all live
once, covering every door.

The consumer's ``submitted`` check is ENFORCED BY THE SERVER, not the client. :func:`react`
stays stateless; the answer PATH records. Each answer door calls :func:`enforce_submitted_check`
after the schema check and before its atomic record: for a form that declares ``submitted`` it
runs the handler through this same chokepoint with the effective answer, refusing the answer on
the handler's per-field errors (the form stays open) or loudly on a handler raise/timeout. It is
a check, never a second recorder — the door that follows is the one recorder. A client that ran
``submitted`` first only shows errors early; the server never trusts it and never skips the check.
The expiry reaper records no consumer answer (it resolves an expired ask with an expiry marker,
never a submitted value), so no submitted check applies there — nothing unvetted can be recorded.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from pydantic import TypeAdapter, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome
from tai42_contract.interactions import (
    AnswerFormat,
    FieldChangedEvent,
    FormOption,
    FormReactionClosedError,
    FormReactionError,
    FormReactionEvent,
    FormReactionHandlerError,
    FormReactionRequestError,
    FormReactions,
    PageAdvancedEvent,
    QuestionFormat,
    SubmittedEvent,
)
from tai42_contract.interactions.models import takes_choice_list
from tai42_contract.ownership import RecordFrame
from tai42_contract.states import StateContext
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions import (
    display_blocks_of,
    display_slot_text,
    options_with_times_written,
    with_times_written,
)
from tai42_kit.model_refusals import refusals_text, refused_fields_text
from tai42_kit.utils.run_bound import RunBound, bounded_run

from tai42_skeleton.conversations import manual_inbound
from tai42_skeleton.conversations.drawn_replies import built_in_text, question_replies
from tai42_skeleton.interactions.answer_check import refused_fields_text as refused_form_text
from tai42_skeleton.interactions.answer_check import schema_mismatch
from tai42_skeleton.interactions.continuation_frame import continuation_frame
from tai42_skeleton.interactions.form_shapes import unsent_choices
from tai42_skeleton.interactions.reaction_failed import ReactionFailureKind, tell_reaction_failed
from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import InteractionStore

logger = logging.getLogger(__name__)

_EVENT_ADAPTER: TypeAdapter[FormReactionEvent] = TypeAdapter(FormReactionEvent)


class SubmittedCheckRejectedError(FormReactionError):
    """The form's ``submitted`` reaction returned per-field errors: the answer is refused and the form stays open.

    Carries the handler's ``errors`` map (field name -> message) so the door can surface it. Distinct from
    :class:`FormReactionHandlerError` (a handler that raised/timed out) — here the handler ran cleanly and
    DECLINED the submission.
    """

    def __init__(self, errors: dict[str, Any]) -> None:
        """Carry the handler's per-field ``errors`` (field name -> message) so the door can surface them."""
        self.errors = errors
        super().__init__(f"submission rejected by the form's submitted check: {errors}")


class _ReactionDeadlineError(FormReactionHandlerError):
    """The handler passed the reaction deadline."""


class _InvalidUpdateError(FormReactionHandlerError):
    """The form update the handler returned does not fit the form.

    The message names what did not fit: fields, slots and keys and the kind of fault, never a value.
    """


def _types_only_schema(schema: dict[str, Any]) -> dict[str, Any]:
    # ``schema`` reduced to a TYPE-only object schema: each property keeps only its ``type`` (and an
    # array its ``items.type``) — no ``enum`` (a reaction may replace a choice list), no shape
    # keyword (a value is checked against its declared shape by the surface before a reaction and
    # by the answer door after submit, never mid-form here), nothing required (the values are
    # partial), unknown properties refused. The one shape both the partial values and a handler's
    # returned ``values`` are type-checked against, judged by the version the form's ``$schema`` names.
    properties = schema.get("properties")
    props: dict[str, Any] = {}
    if isinstance(properties, dict):
        for name, prop in properties.items():
            if not isinstance(prop, dict):
                props[str(name)] = prop
                continue
            typed: dict[str, Any] = {"type": prop["type"]} if "type" in prop else {}
            items = prop.get("items")
            if prop.get("type") == "array" and isinstance(items, dict) and "type" in items:
                typed["items"] = {"type": items["type"]}
            props[str(name)] = typed
    version = {"$schema": schema["$schema"]} if "$schema" in schema else {}
    return {**version, "type": "object", "properties": props, "additionalProperties": False}


def _declared_slots(payload: dict[str, Any]) -> dict[str, str]:
    # Every display ``slot`` name declared across the form's pages, mapped to its block's
    # ``kind`` — the only slots a reaction's ``display`` update may fill, and what each takes.
    slots: dict[str, str] = {}
    pages = payload.get("pages")
    if not isinstance(pages, list):
        return slots
    for page in pages:
        if not isinstance(page, dict):
            continue
        elements = page.get("elements")
        if not isinstance(elements, list):
            continue
        for block in display_blocks_of([element for element in elements if isinstance(element, dict)]):
            if isinstance(block.get("slot"), str):
                slots[block["slot"]] = str(block.get("kind"))
    return slots


def _normalize_event(event: Any, reactions: FormReactions) -> dict[str, Any]:
    # Validate the inbound event (a typed event in-process, its dict form at an HTTP door) against
    # the contract event models and the form's declared triggers, and return the exact
    # ``{kind, field?|page?}`` the handler receives. An event kind or field/page that is not a
    # declared trigger is a caller bug, refused loudly.
    try:
        parsed = _EVENT_ADAPTER.validate_python(event)
    except ValidationError as exc:
        raise FormReactionRequestError(f"invalid reaction event: {refusals_text(FormReactionEvent, exc)}") from None
    if isinstance(parsed, FieldChangedEvent) and parsed.field not in reactions.field_changed:
        raise FormReactionRequestError(f"field_changed event names {parsed.field!r}, not a declared field trigger")
    if isinstance(parsed, PageAdvancedEvent) and parsed.page not in reactions.page_advanced:
        raise FormReactionRequestError(f"page_advanced event names {parsed.page!r}, not a declared page trigger")
    if isinstance(parsed, SubmittedEvent) and not reactions.submitted:
        raise FormReactionRequestError("submitted is not a declared reaction trigger")
    return parsed.model_dump(mode="json")


def _validate_update_values(values: Any, schema: dict[str, Any], declared: set[str]) -> None:
    if not isinstance(values, dict):
        raise _InvalidUpdateError("reaction update 'values' must be an object")
    unknown = set(values) - declared
    if unknown:
        raise _InvalidUpdateError(f"reaction update values name undeclared fields {sorted(unknown)}")
    # A ``None`` member clears its field, so only the members that set a value are type-checked.
    filled = {name: value for name, value in values.items() if value is not None}
    types = _types_only_schema(schema)
    if schema_mismatch(filled, types) is not None:
        mistyped = sorted(name for name in filled if schema_mismatch({name: filled[name]}, types) is not None)
        raise _InvalidUpdateError(f"reaction update values are not of the type of fields {mistyped}")


def _validate_update_options(options: Any, properties: dict[str, Any]) -> None:
    if not isinstance(options, dict):
        raise _InvalidUpdateError("reaction update 'options' must be an object")
    for name, option_list in options.items():
        prop = properties.get(name)
        if not isinstance(prop, dict) or not takes_choice_list(prop):
            raise _InvalidUpdateError(
                f"reaction update options for {name!r} require a choice field: a string "
                f"with a declared list or a choice control, or an array of strings"
            )
        if not isinstance(option_list, list) or not option_list:
            raise _InvalidUpdateError(f"reaction update options for {name!r} must be a non-empty list")
        try:
            for option in option_list:
                FormOption.model_validate(option)
        except ValidationError as exc:
            raise _InvalidUpdateError(
                f"reaction update options for {name!r} are malformed: {refused_fields_text(exc)}"
            ) from None


def _refuse_unsent_choices(options: dict[str, Any], payload: dict[str, Any], time_zone: str | None) -> None:
    question = QuestionFormat(answer_format=AnswerFormat.FORM, format_payload=payload, time_zone=time_zone)
    unsent = unsent_choices(question, options)
    if unsent:
        raise _InvalidUpdateError(
            f"reaction update options add choices the form was not sent with "
            f"to fields not named in reactions.choices: {sorted(unsent)}"
        )


def _validate_update_errors(errors: Any, declared: set[str]) -> None:
    if not isinstance(errors, dict):
        raise _InvalidUpdateError("reaction update 'errors' must be an object")
    unknown = set(errors) - declared
    if unknown:
        raise _InvalidUpdateError(f"reaction update errors name undeclared fields {sorted(unknown)}")
    wordless = sorted(name for name, message in errors.items() if not isinstance(message, str))
    if wordless:
        raise _InvalidUpdateError(f"reaction update error messages must be strings: {wordless}")


def _validate_update_display(display: Any, payload: dict[str, Any]) -> None:
    if not isinstance(display, dict):
        raise _InvalidUpdateError("reaction update 'display' must be an object")
    slots = _declared_slots(payload)
    unknown = set(display) - set(slots)
    if unknown:
        raise _InvalidUpdateError(f"reaction update display names undeclared slots {sorted(unknown)}")
    for name, value in display.items():
        # A text slot shows its value as text, so it takes a scalar that has slot text
        # (display_slot_text: a number only when finite); an image slot takes an image source, which each
        # surface checks as it checks a block's own ``src``. ``None`` leaves either slot unfilled.
        if value is None:
            continue
        if slots[name] == "image":
            if not isinstance(value, str):
                raise _InvalidUpdateError(f"reaction update display slot {name!r} takes an image source string or null")
        elif not isinstance(value, str | int | float | bool):
            raise _InvalidUpdateError(f"reaction update display slot {name!r} takes a string, number, boolean or null")
        else:
            try:
                display_slot_text(value)
            except ValueError:
                raise _InvalidUpdateError(f"reaction update display slot {name!r} takes a finite number") from None


def _validate_update(
    update: Any, schema: dict[str, Any], payload: dict[str, Any], time_zone: str | None = None
) -> dict[str, Any]:
    # Validate a handler's returned FORM UPDATE against the form's own schema: only the four
    # known keys; values/errors only for declared fields (values additionally type-fit the
    # schema, a ``None`` value clearing its field); options only for option-bearing fields, each a
    # non-empty list of FormOption, adding to the choices the field was sent with only where
    # ``choices`` names it; display only for declared display slots. A violation is a handler bug,
    # surfaced loudly. The times are returned in the one spelling a control takes.
    if not isinstance(update, dict):
        raise _InvalidUpdateError("reaction handler must return a form update object")
    extra = set(update) - {"values", "options", "errors", "display"}
    if extra:
        raise _InvalidUpdateError(f"reaction update carries unknown keys {sorted(extra)}")
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    declared = set(properties)
    if update.get("values") is not None:
        _validate_update_values(update["values"], schema, declared)
        update = {**update, "values": with_times_written(schema, update["values"], time_zone)}
    if update.get("options") is not None:
        _validate_update_options(update["options"], properties)
        update = {**update, "options": options_with_times_written(schema, update["options"], time_zone)}
        _refuse_unsent_choices(update["options"], payload, time_zone)
    if update.get("errors") is not None:
        _validate_update_errors(update["errors"], declared)
    if update.get("display") is not None:
        _validate_update_display(update["display"], payload)
    return update


async def _run_reaction(
    *,
    reaction_tool: str,
    identity: str,
    fingerprint: str | None,
    state_ctx: StateContext | None,
    asked_by: list[str],
    record_frames: Sequence[RecordFrame],
    interaction_id: str,
    event: dict[str, Any],
    values: dict[str, Any],
    deadline: float,
) -> Any:
    # The handler runs as the park's identity, inside its ``continuation`` frame, bounded by the one
    # deadline; its saves name the row of the dispatch it runs in. The bound cuts the handler, which
    # may handle that as its own failure; a raise or a deadline miss surfaces LOUDLY as a handler
    # error — never a stale/silent value. STATELESS: nothing is recorded, resolved, or rewritten.
    args = {"interaction_id": interaction_id, "event": event, "values": values}
    bound: RunBound | None = None
    try:
        async with continuation_frame(identity, fingerprint, state_ctx, record_frames), bounded_run(deadline) as bound:
            return await tai42_app.tools.run_tool(reaction_tool, args, continues_chain=asked_by)
    except Exception as exc:
        if isinstance(exc, TimeoutError) and bound is not None and bound.timed_out():
            logger.exception(
                "reaction handler %r for interaction %s exceeded the %ss deadline",
                reaction_tool,
                interaction_id,
                deadline,
            )
            raise _ReactionDeadlineError(
                f"reaction handler {reaction_tool!r} exceeded the {deadline}s deadline"
            ) from exc
        logger.exception("reaction handler %r for interaction %s failed", reaction_tool, interaction_id)
        raise FormReactionHandlerError(f"reaction handler {reaction_tool!r} failed") from exc


async def enforce_submitted_check(
    interaction_id: str,
    answer_format: AnswerFormat,
    format_payload: dict[str, Any] | None,
    answer: Any,
) -> None:
    """Run the form's ``submitted`` reaction ON THE SERVER before the answer records; refuse if it declines.

    The authoritative enforcement of the consumer's submit check: every answer door calls this after the
    schema check (``check_answer``) and BEFORE the atomic record. A no-op unless the interaction is a FORM
    declaring the ``submitted`` trigger (the contract couples that trigger to a ``reaction_tool``). It reuses
    the one :func:`react` chokepoint (the same identity, deadline and update validation), except that a field
    the schema admits without declaring it reaches the handler with the rest of the answer. A client that
    ran ``submitted`` first is only an optimisation for early errors, never the enforcement — the server
    never trusts it and never skips.

    Raises :class:`SubmittedCheckRejectedError` (carrying the handler's per-field ``errors``) when the handler
    declines the submission — the door refuses the answer and the form stays open. Raises
    :class:`FormReactionHandlerError` when the handler raises or times out, and
    :class:`FormReactionClosedError` when the form is no longer open — both refuse loudly; nothing records.
    Returns normally (the answer may record) only when the handler ran cleanly with no errors.
    """
    if answer_format is not AnswerFormat.FORM:
        return
    reactions_raw = (format_payload or {}).get("reactions")
    if reactions_raw is None or not FormReactions.model_validate(reactions_raw).submitted:
        return
    update = await _react(
        interaction_id,
        SubmittedEvent(),
        answer if isinstance(answer, dict) else {},
        extra_fields=True,
        locale=None,
        # A participant's answer refused here is announced by the claim.
        announce_refusal=False,
    )
    errors = update.get("errors")
    if errors:
        raise SubmittedCheckRejectedError(errors)


async def react(
    interaction_id: str,
    event: Any,
    partial_values: Any,
    *,
    locale: str | None,
    announce_refusal: bool = True,
) -> dict[str, Any]:
    """Run the open form's reaction for ``event`` with the values filled so far; return its FORM UPDATE.

    Raises :class:`FormReactionClosedError` when the interaction is not an open reacting form,
    :class:`FormReactionRequestError` for a malformed event / partial values, and
    :class:`FormReactionHandlerError`, which is logged here, when the handler raises, times out, or
    returns an invalid update. STATELESS — the durable record is never touched.

    ``locale`` is the language hint of the person's request, by which a refused one is told.
    ``announce_refusal`` announces a submitted form the handler refuses, on a manual thread, as a refused
    reply; a door whose caller is not the participant passes ``False``.
    """
    return await _react(
        interaction_id,
        event,
        partial_values,
        extra_fields=False,
        locale=locale,
        announce_refusal=announce_refusal,
    )


def reaction_deadline_seconds(reactions: FormReactions) -> float:
    """The seconds one reaction of the form may take: its own where it sets them, else the installation's."""
    if reactions.deadline_seconds is not None:
        return reactions.deadline_seconds
    return interactions_settings().reaction_deadline_seconds


async def _react(
    interaction_id: str,
    event: Any,
    partial_values: Any,
    *,
    extra_fields: bool,
    locale: str | None,
    announce_refusal: bool,
) -> dict[str, Any]:
    # ``extra_fields`` admits values under names the form does not declare: a submitted answer already
    # passed the form's own schema, which decides them; mid-form values are declared fields alone.
    if not interactions_store_configured():
        # With no store configured no interaction can exist — the same closed signal a
        # missing interaction gives, so the door is no configured oracle.
        raise FormReactionClosedError(built_in_text("reaction_not_open"))
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await store.get_state(r, interaction_id)
        replies = question_replies(interaction_id, state, inbound_locale=locale)
        if state is None or state.status != "pending":
            raise FormReactionClosedError(await replies.text("reaction_not_open"))
        request = state.request
        if request.reaction_tool is None or request.answer_format is not AnswerFormat.FORM:
            raise FormReactionClosedError(await replies.text("reaction_unsupported"))
        payload = request.format_payload or {}
        schema = payload.get("schema")
        reactions_raw = payload.get("reactions")
        if not isinstance(schema, dict) or request.continuation_identity is None or reactions_raw is None:
            # A persisted reacting form always carries a schema, a continuation identity, and a
            # reactions block (the request model enforces it); reaching here is a platform bug.
            raise RuntimeError(f"reacting interaction {interaction_id!r} is missing its schema/identity/reactions")
        reactions = FormReactions.model_validate(reactions_raw)
        normalized_event = _normalize_event(event, reactions)
        if not isinstance(partial_values, dict):
            raise FormReactionRequestError(await replies.text("reaction_values_not_object"))
        mismatch = schema_mismatch(partial_values, {**_types_only_schema(schema), "additionalProperties": extra_fields})
        if mismatch is not None:
            raise FormReactionRequestError(await replies.text("reaction_values_schema", detail=mismatch[0]))
        fingerprint = await store.continuation_fingerprint(r, interaction_id)
        identity = request.continuation_identity
        state_ctx = request.continuation_state_context
        reaction_tool = request.reaction_tool
        asked_by = list(request.asked_by)
        time_zone = request.time_zone
    values = with_times_written(schema, partial_values, time_zone)
    try:
        # The handler runs OUTSIDE the store connection: a reaction touches no durable state.
        returned = await _run_reaction(
            reaction_tool=reaction_tool,
            identity=identity,
            fingerprint=fingerprint,
            state_ctx=state_ctx,
            asked_by=asked_by,
            record_frames=request.record_frames,
            interaction_id=interaction_id,
            event=normalized_event,
            values=values,
            deadline=reaction_deadline_seconds(reactions),
        )
        update = _validate_update(returned, schema, payload, time_zone)
    except FormReactionHandlerError as exc:
        failure_kind: ReactionFailureKind = "timed_out" if isinstance(exc, _ReactionDeadlineError) else "failed"
        if isinstance(exc, _InvalidUpdateError):
            failure_kind = "invalid_update"
            logger.error(  # noqa: TRY400 - the error's text says what did not fit, a traceback adds nothing
                "reaction handler %r for interaction %s failed: %s: %s",
                reaction_tool,
                interaction_id,
                failure_kind,
                exc,
            )
        await tell_reaction_failed(
            reaction_tool=reaction_tool,
            interaction_id=interaction_id,
            trigger=normalized_event["kind"],
            failure_kind=failure_kind,
        )
        raise
    errors = update.get("errors")
    if announce_refusal and normalized_event["kind"] == "submitted" and errors:
        reason = refused_form_text(errors, schema, partial_values)
        manual_inbound.announce_refused_reply(
            interaction_id,
            partial_values,
            AnswerClaim(AnswerClaimOutcome.REFUSED, reason=reason, errors=errors),
            params=None,
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
    return update
