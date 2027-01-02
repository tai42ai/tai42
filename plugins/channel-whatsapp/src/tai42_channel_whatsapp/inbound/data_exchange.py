"""One ``data_exchange`` step of an endpoint-driven WhatsApp form, translated onto the platform's seams.

This module is a pure TRANSLATOR between Meta's decrypted step request and the platform's two form
seams — the one form-shape check (``tai42_app.interactions.form_shape_errors``) and the one reaction
chokepoint (``tai42_app.interactions.react``) — it holds no business logic:

* recover the form from its ``flow_token`` (an ask's holds the interaction id → its
  :class:`~tai42_channel_whatsapp.endpoint_form_sidecar.EndpointForm` sidecar; an ask-less form's the
  schema hash → its notify sidecar; a token whose form is not open raises
  :class:`FlowTokenInvalidError`), read each per-case field's answer from its shown case, and coerce
  the values filled so far (:mod:`~tai42_channel_whatsapp.inbound.step_values`, over the form's
  screen geometry of :mod:`~tai42_channel_whatsapp.inbound.form_geometry`). A step advance checks
  THIS screen's fields (nothing demanded), a submit the whole answer; a broken shape keeps the
  person on the screen with each failing field's sentence bound to its ``error-message`` and the
  refusal line as the snackbar. Only a clean check runs a DECLARED consumer reaction, whose FORM
  UPDATE is translated into the vendor ``{screen, data}`` response (per-field errors → the snackbar;
  values/options/display → the screen data, a ``None`` value emptying its control). The ``data`` of
  a response becomes the screen's state, so every answer carries a screen's whole data: one that
  keeps the person on the screen starts from the whole data the action carried, each control holding
  the value the person left in it; a clean advance names the next screen, built from the carriers
  the request carried; a clean submit completes the Flow;
* anything a seam raises (closed/malformed/handler-fail/deadline) surfaces as the vendor's error
  surface (a screen ``error_message``) plus a LOUD log — never a stale or silent value.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any, NamedTuple

from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelInputError
from tai42_contract.interactions import (
    AnswerFormat,
    FieldChangedEvent,
    FormReactionError,
    FormReactionEvent,
    FormReactionEventKind,
    FormReactionHandlerError,
    FormReactions,
    FormShapeKind,
    PageAdvancedEvent,
    QuestionFormat,
    ShapeReply,
    SubmittedEvent,
    shape_reply,
)

from tai42_channel_whatsapp.control_texts import control_code
from tai42_channel_whatsapp.endpoint_form_sidecar import EndpointForm, get_endpoint_form
from tai42_channel_whatsapp.flow_form_sidecar import CachedFlowForm, get_cached_flow_form
from tai42_channel_whatsapp.flow_token import FlowToken, NoticeFormToken, read_flow_token
from tai42_channel_whatsapp.flows import FORM_ENTRY_SCREEN, SUCCESS_SCREEN, page_screen_id
from tai42_channel_whatsapp.flows_components import (
    component_names,
    number_keypads,
    number_read_fields,
    payload_labels,
)
from tai42_channel_whatsapp.flows_data_budget import require_screen_data_fits
from tai42_channel_whatsapp.flows_date_time import field_of, joined_values, split_parts
from tai42_channel_whatsapp.flows_dates import (
    floor_carriers,
    forwarded_bound_carriers,
    schema_with_sent_date_bounds,
)
from tai42_channel_whatsapp.flows_endpoint import (
    REACTION_EVENT_KEY,
    REACTION_FIELD_KEY,
    REACTION_PAGE_KEY,
    RESERVED_REACTION_KEYS,
    error_carriers,
    error_fields,
    same_screen_floor_starts,
)
from tai42_channel_whatsapp.flows_resolve import (
    form_drawing_order,
    slot_datanames,
    slot_keys,
)
from tai42_channel_whatsapp.flows_screen_data import review_choices
from tai42_channel_whatsapp.flows_send_data import compared_data, field_init_value
from tai42_channel_whatsapp.inbound.form_geometry import form_geometry, screen_fields
from tai42_channel_whatsapp.inbound.form_lines import caller_sentence, form_texts, refused_line
from tai42_channel_whatsapp.inbound.form_update import drawn_update, update_data, with_dropped_picks
from tai42_channel_whatsapp.inbound.step_values import (
    answer_with_update,
    filled_values,
    partial_values,
    read_split_answers,
)

logger = logging.getLogger(__name__)


class FlowTokenInvalidError(Exception):
    """The request's ``flow_token`` names no open endpoint-driven form (the HTTP door answers 427).

    ``token`` is that token, which names the conversation whatever became of the form; ``None`` where the
    request held none this channel makes.
    """

    def __init__(self, token: FlowToken | None) -> None:
        """Hold the ``token`` whose form is not open."""
        super().__init__("the flow token names no open endpoint-driven form")
        self.token = token


class _BrokenField(NamedTuple):
    """A field whose value is refused: the reply its control shows and the one the error line gives for it."""

    field: str
    missing: bool
    control: str
    line: ShapeReply


async def _resolve_form(token: FlowToken) -> tuple[EndpointForm, CachedFlowForm | None]:
    """The endpoint-driven form a flow token names, with its ask-less sidecar (``None`` for an ask).

    An ask's token carries its interaction id, resolving its :class:`EndpointForm` sidecar; its reactions
    may run. An ask-less form's carries its schema hash, resolving the notify sidecar; such a form
    reacts to nothing, and its sentences and date bound values ride the request. Raises
    :class:`FlowTokenInvalidError` on a miss.
    """
    if isinstance(token, NoticeFormToken):
        cached = await get_cached_flow_form(token.schema_hash)
        if cached is None:
            logger.warning("whatsapp flow endpoint: no form sidecar for the ask-less form %s", token.name)
            raise FlowTokenInvalidError(token)
        form = EndpointForm(
            schema=cached.schema,
            pages=cached.pages,
            reactions=None,
            option_fields=cached.option_fields,
            invalid={},
            required={},
        )
        return form, cached
    endpoint_form = await get_endpoint_form(token.interaction_id)
    if endpoint_form is None:
        logger.warning("whatsapp flow endpoint: no open endpoint-driven form for question %s", token.name)
        raise FlowTokenInvalidError(token)
    return endpoint_form, None


async def handle_data_exchange(payload: dict[str, Any]) -> dict[str, Any]:
    """Run one ``data_exchange``: check the shapes, run any declared reaction, and answer the vendor."""
    token = read_flow_token(payload.get("flow_token"))
    screen = payload.get("screen")
    screen = screen if isinstance(screen, str) and screen else FORM_ENTRY_SCREEN
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    if token is None:
        logger.warning("whatsapp flow endpoint: a request carried no flow token of this channel")
        raise FlowTokenInvalidError(None)
    form, askless_sidecar = await _resolve_form(token)
    # An ask-less endpoint-driven form declares every date field's bound carriers on every screen.
    every_screen = askless_sidecar is not None
    data = read_split_answers(form, screen, data)
    properties = form.schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    reactions = (
        FormReactions.model_validate(form.reactions) if askless_sidecar is None and form.reactions else FormReactions()
    )

    partial = partial_values(data, properties)
    # The person's values each failure answer floors from, once the form's date bounds are read.
    shown: dict[str, Any] | None = None
    event: FormReactionEvent | None = None
    try:
        if askless_sidecar is not None:
            form = _with_sent_date_bounds(form, askless_sidecar.date_bounds, data)
        shown = filled_values(partial)
        event = _build_event(data)
        if event is None:
            logger.error("whatsapp flow request for %s carried no recognised event marker", token.name)
            return await _error_response(token, form, screen, data, "", answer=shown)
        if isinstance(event, FieldChangedEvent):
            return await _answer_field_change(event, reactions, screen, token, form, partial, data)
        refusal = await _shape_refusal(token, form, screen, event, partial, data)
        if refusal is not None:
            return refusal
        update: dict[str, Any] = {}
        declared = (isinstance(event, SubmittedEvent) and reactions.submitted) or (
            isinstance(event, PageAdvancedEvent) and event.page in reactions.page_advanced
        )
        if declared:
            update = await _react(token, event, partial, form, data)
        return await _translate_update(event, update, screen, token, form, partial, data, every_screen=every_screen)
    except FormReactionError as exc:
        # The reaction door refused or failed; its reason fills the could-not-update line.
        _log_reaction_failure(token, event, exc)
        reason = exc.reason
    except ChannelInputError:
        # A date bound carrier the request lacks or echoes in a shape the send never gave it, or a reaction
        # result this channel cannot render (e.g. an option second line past Meta's cap), is the same
        # class as a failed reaction: logged loudly, answered with the vendor error. Its text is this
        # channel's own vendor message, never shown to the person.
        logger.exception(
            "whatsapp flow request for %s carried a malformed date bound or an update WhatsApp cannot render",
            token.name,
        )
        reason = ""
    except Exception:
        logger.exception("whatsapp flow request for %s failed; surfacing the vendor error", token.name)
        reason = ""
    # Read outside the handlers: a failed read would carry the refusal, whose text can quote a typed value.
    return await _error_response(token, form, screen, data, reason, answer=shown)


def _log_reaction_failure(token: FlowToken, event: FormReactionEvent | None, exc: FormReactionError) -> None:
    # The reaction logged its handler's failure itself. Any other refusal's sentence can quote what the person
    # typed, so its kind alone is logged, beside the event it refused.
    if not isinstance(exc, FormReactionHandlerError):
        logger.error(
            "whatsapp flow request for %s: the reaction to %s failed: %s; surfacing the vendor error",
            token.name,
            None if event is None else event.model_dump(mode="json"),
            type(exc).__name__,
        )


async def _answer_field_change(
    event: FieldChangedEvent,
    reactions: FormReactions,
    screen: str,
    token: FlowToken,
    form: EndpointForm,
    partial: dict[str, Any],
    data: dict[str, Any],
) -> dict[str, Any]:
    """The same-screen answer to a ``field_changed`` request: the reaction's update applied to ``screen``.

    The START of a date-range END drawn on the same screen
    (:func:`~tai42_channel_whatsapp.flows_endpoint.same_screen_floor_starts`) fires the request with
    or without a declared reaction; without one, no reaction runs and the answer refreshes the
    END's floor (:func:`_screen_answer`). Any other field the form declares no ``field_changed``
    reaction for is logged and answered with the vendor error.
    """
    if event.field in reactions.field_changed:
        update = await _react(token, event, partial, form, data)
    elif event.field in _floor_starts(form, screen):
        update = {}
    else:
        logger.error("whatsapp flow request for %s names undeclared field trigger %r", token.name, event.field)
        return await _error_response(token, form, screen, data, "", answer=filled_values(partial))
    answer = answer_with_update(partial, update)
    updated = await update_data(update, form, data, screen, token)
    return _fitting(form, {"screen": screen, "data": _screen_answer(form, screen, data, updated, answer=answer)})


def _floor_starts(form: EndpointForm, screen: str) -> set[str]:
    # The fields of ``screen`` whose pick refreshes a same-screen date-range END's floor.
    properties, _, _, range_merges = form_geometry(form)
    fields_by_screen, current = screen_fields(form, screen)
    this_fields = fields_by_screen[current] if current is not None else []
    return same_screen_floor_starts(this_fields, properties, set(form.option_fields), range_merges)


def _floors(form: EndpointForm, fields: list[str], answer: dict[str, Any]) -> dict[str, str]:
    # The floor carrier of each date-range END among ``fields`` whose picker draws its START's
    # floor, for the values ``answer`` holds.
    properties, _, _, range_merges = form_geometry(form)
    names = component_names(properties)
    return floor_carriers(properties, names, set(form.option_fields), range_merges, fields, answer)


def _with_sent_date_bounds(form: EndpointForm, declared: dict[str, list[str]], data: dict[str, Any]) -> EndpointForm:
    """An ask-less ``form`` whose schema carries the date bounds its send gave, read back from ``data``.

    The sidecar schema holds no bound values (each send carries them), so the shape check and every
    later step read the bounds ``declared`` (the sidecar's per-field bound keys, fixed per published
    Flow) from the carriers the request echoes
    (:func:`~tai42_channel_whatsapp.flows_dates.schema_with_sent_date_bounds`). Raises
    ``ChannelInputError`` naming a declared carrier the request lacks or echoes in another shape.
    """
    properties, _, _, merges = form_geometry(form)
    schema = schema_with_sent_date_bounds(form.schema, component_names(properties), merges, declared, data)
    return dataclasses.replace(form, schema=schema)


async def _react(
    token: FlowToken, event: FormReactionEvent, partial: dict[str, Any], form: EndpointForm, data: dict[str, Any]
) -> dict[str, Any]:
    """Run the consumer's reaction; its FORM UPDATE (empty when it returned none) over the picks ``data`` holds.

    The update comes back with the held picks its replaced choice lists no longer offer dropped
    (:func:`with_dropped_picks`), so every answer built from it — the same screen, the next one, or
    a submit's completion — reads the same fold.
    """
    if isinstance(event, FieldChangedEvent):
        event = FieldChangedEvent(field=field_of(form.schema, event.field))
    values = joined_values(form.schema, partial, half=False)
    update = drawn_update(await tai42_app.interactions.react(token.name, event, values) or {}, form)
    return with_dropped_picks(update, form, data)


def _fitting(form: EndpointForm, answer: dict[str, Any]) -> dict[str, Any]:
    """``answer``, which keeps ``form`` open, once its data fits the form's data budget.

    Raises ``ChannelInputError`` when it does not (:func:`require_screen_data_fits`).
    """
    require_screen_data_fits(form.pages, answer["data"], endpoint=True)
    return answer


def _build_event(data: dict[str, Any]) -> FormReactionEvent | None:
    """The EVENT a ``data_exchange`` payload names via its markers, or ``None`` when malformed."""
    kind = data.get(REACTION_EVENT_KEY)
    if kind == FormReactionEventKind.FIELD_CHANGED:
        field = data.get(REACTION_FIELD_KEY)
        return FieldChangedEvent(field=field) if isinstance(field, str) and field else None
    if kind == FormReactionEventKind.PAGE_ADVANCED:
        page = data.get(REACTION_PAGE_KEY)
        return PageAdvancedEvent(page=page) if isinstance(page, str) and page else None
    if kind == FormReactionEventKind.SUBMITTED:
        return SubmittedEvent()
    return None


async def _error_response(
    token: FlowToken,
    form: EndpointForm,
    screen: str,
    data: dict[str, Any],
    reason: str,
    *,
    answer: dict[str, Any] | None,
) -> dict[str, Any]:
    """Keep the form on its current screen, as the person left it, and show the could-not-update notice.

    The notice is the conversation's could-not-update line, its ``{reason}`` the given ``reason`` (the
    reaction door's own sentence, or empty when the failure carries none a person may read). A broken
    shape is never this notice: it names the field. ``answer`` is the person's values the
    screen's END pickers floor from (:func:`_screen_answer`), ``None`` when the form's date bounds
    could not be read.
    """
    notice = (await form_texts(token)).text("form_update_failed", reason=reason)
    return {"screen": screen, "data": _screen_answer(form, screen, data, {"error_message": notice}, answer=answer)}


def _screen_answer(
    form: EndpointForm,
    screen: str,
    data: dict[str, Any],
    overrides: dict[str, Any],
    *,
    answer: dict[str, Any] | None,
    clear_errors: bool = False,
) -> dict[str, Any]:
    """The ``data`` of an answer that keeps the person on ``screen``: the screen's whole data.

    The data an answer carries becomes the screen's state, so it starts from the screen's whole data
    the action carried (every request key but the values and the event markers). Each of the
    screen's controls gets its ``__init`` set to the value the person left in it (a merged range
    END has none — its START's value is the pair's object), so the answer never puts back a value
    they changed. With ``clear_errors`` (the screen's values passed the shape check) each of its
    ``error-message`` bindings is cleared (a merged range's to the object of two empty strings).
    Each of the screen's date-range END pickers drawing its START's floor gets the floor ``answer``
    gives (:func:`~tai42_channel_whatsapp.flows_dates.floor_carriers`, the values the shape check
    reads); ``answer`` is ``None`` when the form's date bounds could not be read, which keeps the
    floor the request echoed. ``overrides`` apply last.
    """
    properties = form.schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    names = component_names(properties)
    fields_by_screen, current = screen_fields(form, screen)
    this_fields = fields_by_screen[current] if current is not None else []
    out = {key: value for key, value in data.items() if key not in properties and key not in RESERVED_REACTION_KEYS}
    for name in this_fields:
        if name in data:
            out[f"{names[name]}__init"] = data[name]
    if clear_errors:
        bound, range_merges = _error_bindings(form, properties, names)
        cleared = error_carriers(this_fields, names, bound, range_merges, {})
        out.update({key: value for key, value in cleared.items() if key in out})
    if answer is not None:
        out.update(_floors(form, this_fields, answer))
    out.update(overrides)
    return out


def _error_bindings(
    form: EndpointForm, properties: dict[str, Any], names: dict[str, str]
) -> tuple[frozenset[str], dict[str, str]]:
    # The fields binding an ``error-message`` and the form's ``END -> START`` range merge map.
    _, _, _, range_merges = form_geometry(form)
    required_raw = form.schema.get("required")
    required = {str(name) for name in required_raw} if isinstance(required_raw, list) else set()
    return error_fields(properties, required, set(form.option_fields), names, set(range_merges)), range_merges


async def _shape_refusal(
    token: FlowToken,
    form: EndpointForm,
    screen: str,
    event: FormReactionEvent,
    partial: dict[str, Any],
    data: dict[str, Any],
) -> dict[str, Any] | None:
    """The same-screen refusal for a step or submit whose filled values break a declared shape, else ``None``."""
    answer = filled_values(partial)
    errors = _shape_errors(form, screen, event, answer, folded=False)
    return await _refusal(token, form, screen, data, errors, {}, answer) if errors else None


def _shape_errors(
    form: EndpointForm, screen: str, event: FormReactionEvent, answer: dict[str, Any], *, folded: bool
) -> list[_BrokenField]:
    """Each field of ``answer`` that breaks a declared shape, as a step or a submit is checked.

    A step advance checks THIS screen's fields: the person's own values (``folded`` False) with
    nothing demanded, as WhatsApp demands the screen's required controls itself; the answer a
    reaction folded (``folded`` True) with the screen's required fields demanded, as the reaction
    can withdraw a pick. A submit checks the whole answer. A picker's membership in a per-send
    option list is never refused here (the list it drew is the list it offers; the answer door
    judges membership against the stored list).
    """
    question = QuestionFormat(
        answer_format=AnswerFormat.FORM,
        format_payload={"schema": form.schema, **({"reactions": form.reactions} if form.reactions else {})},
    )
    if isinstance(event, PageAdvancedEvent):
        fields_by_screen, current = screen_fields(form, screen)
        this_fields = fields_by_screen[current] if current is not None else []
        errors = tai42_app.interactions.form_shape_errors(question, answer, fields=this_fields, partial=not folded)
    else:
        this_fields = list(form.schema["properties"])
        errors = tai42_app.interactions.form_shape_errors(question, answer)
    half_filled = _half_filled(form, answer, this_fields, {error.field for error in errors})
    broken = [
        _BrokenField(
            field=error.field,
            missing=error.kind is FormShapeKind.REQUIRED,
            control=control_code(error.kind, error.params),
            line=shape_reply(error.kind, error.params),
        )
        for error in errors
        if not (error.kind is FormShapeKind.ENUM and error.field in form.option_fields)
    ]
    return [*broken, *half_filled]


def _half_filled(
    form: EndpointForm, answer: dict[str, Any], fields: list[str], failing: set[str]
) -> list[_BrokenField]:
    """The missing part of each date and time among ``fields`` of which ``answer`` fills only one, none ``failing``.

    The error line shows the control's own text for it: the shape that part must take.
    """
    errors: list[_BrokenField] = []
    for parts in split_parts(form.schema).values():
        missing = [name for name in parts if name not in answer and name in fields]
        if len(missing) != 1 or failing & set(parts):
            continue
        code = control_code(FormShapeKind.FORMAT, {"format": form.schema["properties"][missing[0]]["format"]})
        errors.append(_BrokenField(field=missing[0], missing=False, control=code, line=ShapeReply(code, {})))
    return errors


async def _refusal(
    token: FlowToken,
    form: EndpointForm,
    screen: str,
    data: dict[str, Any],
    errors: list[_BrokenField],
    updated: dict[str, Any],
    answer: dict[str, Any],
) -> dict[str, Any]:
    """Keep the form on ``screen`` with each of ``errors`` shown, over the screen data ``updated`` holds.

    Each failing field on the screen shows its sentence — the caller's ``required`` for a missing
    value or ``invalid`` for any other shape, else the conversation's text of the control's reply — in its
    ``error-message`` (a merged range end's on its own end of the pair's one error object); every
    other field's is cleared; the snackbar is the conversation's refusal line, listing each failing
    field's label and sentence (:func:`refused_line`). The answer carries the screen's whole data
    (:func:`_screen_answer`, its floors from the checked ``answer``) with ``updated`` (a
    reaction's update, :func:`update_data`) laid on before the sentences.
    """
    properties = form.schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    fields_by_screen, current = screen_fields(form, screen)
    this_fields = fields_by_screen[current] if current is not None else []
    names = component_names(properties)
    labels = payload_labels(properties)
    bound, range_merges = _error_bindings(form, properties, names)
    shown: dict[str, str] = {}
    items: list[tuple[str, str]] = []
    texts = await form_texts(token)
    for error in errors:
        sentence = caller_sentence(form, data, names, error.field, "required" if error.missing else "invalid")
        if error.field in this_fields:
            shown[error.field] = sentence or texts.text(error.control)
        line = sentence or texts.text(error.line.code, **error.line.tokens)
        items.append((labels.get(error.field, error.field), line))
    out: dict[str, Any] = {**updated, **error_carriers(this_fields, names, bound, range_merges, shown)}
    out["error_message"] = refused_line(texts, items)
    return {"screen": screen, "data": _screen_answer(form, screen, data, out, answer=answer)}


async def _translate_update(
    event: FormReactionEvent,
    update: dict[str, Any],
    screen: str,
    token: FlowToken,
    form: EndpointForm,
    partial: dict[str, Any],
    data: dict[str, Any],
    every_screen: bool,
) -> dict[str, Any]:
    """Answer a clean step or submit, with any reaction's FORM UPDATE applied.

    An update that sets values is checked again on the answer it leaves (:func:`answer_with_update`),
    a step's with the screen's required fields demanded (:func:`_shape_errors`): a broken shape or a
    missing required value keeps the form on its screen, built from the update, with each failing
    field's sentence (:func:`_refusal`). Otherwise a clean
    ``submitted`` completes the Flow (the terminal SUCCESS response, carrying the answer
    as the completion ``params``); reaction errors keep the form on its screen with an
    ``error_message``. A clean ``page_advanced`` advances to the next screen, built from the
    carriers the request carried with the update applied; on the last screen it stays. Staying,
    the answer is the screen's whole data with its field sentences cleared (its values passed the
    shape check) and the update applied. ``every_screen`` is True for an ask-less form, whose every
    screen declares every date field's bound carriers.
    """
    errors = update.get("errors") or {}
    answer = answer_with_update(partial, update)
    if update.get("values") and not errors:
        refused = _shape_errors(form, screen, event, answer, folded=True)
        if refused:
            updated = await update_data(update, form, data, screen, token)
            return _fitting(form, await _refusal(token, form, screen, data, refused, updated, answer))
    if isinstance(event, SubmittedEvent) and not errors:
        properties, _, _, merges = form_geometry(form)
        return _completion(token, properties, payload_labels(properties), merges, answer)
    if isinstance(event, PageAdvancedEvent) and not errors:
        advanced = await _advance_screen(token, screen, form, data, update, answer, every_screen)
        if advanced is not None:
            return _fitting(form, advanced)
    updated = await update_data(update, form, data, screen, token)
    kept = _screen_answer(form, screen, data, updated, answer=answer, clear_errors=True)
    return _fitting(form, {"screen": screen, "data": kept})


def _completion(
    token: FlowToken,
    properties: dict[str, Any],
    labels: dict[str, str],
    merges: dict[str, str],
    answer: dict[str, Any],
) -> dict[str, Any]:
    """The terminal SUCCESS response that completes an endpoint-driven Flow and sends the answer back.

    The completed answer rides ``extension_message_response.params``, keyed by the same
    human-readable labels the static Flow's completion uses, so the inbound ``nfm_reply`` decode
    maps them back to the schema keys uniformly; ``params.flow_token`` is the request's own token.
    ``answer`` is the values filled with any the submit reaction set laid over them
    (:func:`answer_with_update`); a field the reaction cleared is not in it. The label keys come in
    the Flow's drawing order (:func:`form_drawing_order` over ``merges``, the form's ``END ->
    START`` range merges): each ``timeOf`` time right after its date, and a merged range END with
    its time right after the START's time.
    """
    params: dict[str, Any] = {"flow_token": token.wire}
    for name in form_drawing_order(list(properties), properties, merges):
        if name in answer:
            params[labels[name]] = answer[name]
    return {"screen": SUCCESS_SCREEN, "data": {"extension_message_response": {"params": params}}}


def _forwarded_carriers(
    data: dict[str, Any],
    names: dict[str, str],
    later_fields: list[str],
    review_lists: list[str],
    later_slots: list[str],
    bound_carriers: list[str],
) -> dict[str, Any]:
    # The carriers the next screen declares that the request carried — each later field's
    # ``__init``/``__ds``/``__err``, every ``__invalid`` and ``__required``, the
    # ``__ds`` of each field a later review page draws, the later pages' display slots and the date
    # ``bound_carriers`` it declares — passed on verbatim. The rest of the screen's data (its own fields'
    # carriers, the ``__val`` carriers and compared values rebuilt for each screen, its own page's slots) is
    # not the next screen's.
    keys = {f"{names[name]}{suffix}" for name in later_fields for suffix in ("__init", "__ds", "__err")}
    keys |= {f"{cname}{suffix}" for cname in names.values() for suffix in ("__invalid", "__required")}
    keys |= {f"{names[name]}__ds" for name in review_lists}
    keys |= set(later_slots)
    keys |= set(bound_carriers)
    return {key: value for key, value in data.items() if key in keys}


async def _advance_screen(
    token: FlowToken,
    screen: str,
    form: EndpointForm,
    data: dict[str, Any],
    update: dict[str, Any],
    answer: dict[str, Any],
    every_screen: bool,
) -> dict[str, Any] | None:
    """The next-screen response for a clean page advance, or ``None`` when there is no next screen.

    Stateless: the next screen's whole data is the carriers the step footer carried for it (each
    later field's ``__init``/``__ds``/``__err`` and the bound
    carriers its ``CalendarPicker`` binds — every date field's bound carriers when ``every_screen`` —
    every ``__invalid`` and ``__required``, the lists a later review page draws, and the later
    pages' display slots — each as the send
    started it or a reaction since set it), the values the later fields' conditions compare with, each in the
    kind the next screen reads its controlling field in
    (:func:`~tai42_channel_whatsapp.flows_send_data.compared_data`), and a ``__val`` carrier for each field
    collected so far — the control-shaped value the request carried (a merged range START its pair's object) —
    with the update applied on top (:func:`update_data`). Each later date-range END picker
    drawing its START's floor gets the floor the collected ``answer`` gives
    (:func:`~tai42_channel_whatsapp.flows_dates.floor_carriers`).
    """
    properties, resolved, _, range_merges = form_geometry(form)
    names = component_names(properties)
    fields_by_screen, current = screen_fields(form, screen)
    if current is None or current + 1 >= len(fields_by_screen):
        return None
    next_screen = page_screen_id(current + 1)
    merged_ends = set(range_merges)
    option_fields = set(form.option_fields)
    later = [field for group in fields_by_screen[current + 1 :] for field in group]
    bound_carriers = forwarded_bound_carriers(
        properties, names, option_fields, range_merges, later, every_screen=every_screen
    )
    collected = [field for group in fields_by_screen[: current + 1] for field in group]
    later_pages = resolved[current + 1 :]
    data_out = _forwarded_carriers(
        data,
        names,
        later,
        review_choices(collected, later_pages, properties, option_fields),
        slot_keys(later_pages, slot_datanames(resolved)),
        bound_carriers,
    )
    number_read = number_read_fields(
        fields_by_screen[current + 1], number_keypads(properties, option_fields), endpoint=True
    )
    drawn = [name for name in later if name not in merged_ends]
    data_out.update(compared_data(drawn, properties, names, number_read))
    for name in collected:
        if name in merged_ends:
            # A merged END carries no value of its own — its START holds the pair's object ``__val``.
            continue
        if name in data:
            value = data[name]
        elif name in range_merges.values():
            value = {"start-date": "", "end-date": ""}
        else:
            prop = properties.get(name)
            value = field_init_value(name, prop if isinstance(prop, dict) else {}, {})
        data_out[f"{names[name]}__val"] = value
    data_out.update(_floors(form, later, answer))
    data_out.update(await update_data(update, form, data, next_screen, token))
    return {"screen": next_screen, "data": data_out}
