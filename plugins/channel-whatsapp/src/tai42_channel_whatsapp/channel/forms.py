"""WhatsApp-Flow form send: the form ask (ask delivery) and the ask-less notify.

Both build and validate the per-send Flow and its data before any network work,
resolve one published Flow per Flow identity
(:mod:`tai42_channel_whatsapp.channel.flow_publishing`), and send
the Flow message. The ask reserves a correlation; the ask-less notify's token names its
schema instead.
"""

from __future__ import annotations

from functools import partial
from typing import Any, Literal

from tai42_contract.channels import ChannelDelivery, ChannelDeliveryError, ChannelInputError, ChannelNotification
from tai42_contract.conversations import ResolvedReplyTexts
from tai42_contract.interactions.models import FormReactions, FormWording

from tai42_channel_whatsapp.channel.flow_publishing import resolve_flow_id
from tai42_channel_whatsapp.channel.media import send_media_prelude
from tai42_channel_whatsapp.channel.notifications import send_location_part
from tai42_channel_whatsapp.channel.send_order import await_previous_delivery
from tai42_channel_whatsapp.client import (
    SentMessage,
    send_flow,
)
from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.control_texts import CONTROL_REPLY_TEXTS, CONTROL_TEXT_MAX_CHARS
from tai42_channel_whatsapp.conversation_texts import conversation_texts
from tai42_channel_whatsapp.correlation import release_pending, reserve_pending
from tai42_channel_whatsapp.deployment import door_address
from tai42_channel_whatsapp.endpoint_form_sidecar import EndpointForm, cache_endpoint_form, drop_endpoint_form
from tai42_channel_whatsapp.flow_form_sidecar import cache_flow_form
from tai42_channel_whatsapp.flow_pictures import embed_page_pictures
from tai42_channel_whatsapp.flow_token import AskFormToken, NoticeFormToken
from tai42_channel_whatsapp.flows import (
    FALSE_LABEL,
    FORM_ENTRY_SCREEN,
    TRUE_LABEL,
    build_form_flow,
    form_date_bounds,
    form_needs_endpoint,
)
from tai42_channel_whatsapp.flows_components import component_names, field_control, payload_labels
from tai42_channel_whatsapp.flows_data_budget import require_screen_data_fits
from tai42_channel_whatsapp.flows_dates import schema_without_date_bound_values
from tai42_channel_whatsapp.flows_readback import named_option_fields
from tai42_channel_whatsapp.flows_resolve import pages_without_picture_content, pages_without_slot_content
from tai42_channel_whatsapp.flows_send_data import build_flow_data
from tai42_channel_whatsapp.flows_shapes import ERROR_MESSAGE_MAX_CHARS
from tai42_channel_whatsapp.settings import require_delivery_secret, whatsapp_settings

# Meta's cap on the Flow message's ``flow_cta`` (the chat button that opens the Flow): up to 20
# characters, no emoji. The documented numbers disagree (pywa mirrors 20, Meta's "Sending a Flow"
# guide advises 30); the stricter 20 is enforced as the cap.
_OPEN_LABEL_MAX_CHARS = 20

# Meta caps the Flow message's ``interactive.body.text`` at this many characters. A door-rejection
# re-send carries the conversation's refusal text with the door's own reason in every ``{reason}``
# token: the door line is bounded at ``DOOR_REJECTION_MAX_CHARS`` before it rides the body, and the
# text at its longest is capped at the body size.
FLOW_BODY_MAX_CHARS = 1024
DOOR_REJECTION_MAX_CHARS = 500
# Meta caps a text message body at this many characters. The closing sentence a refused answer at
# the re-send cap draws rides a text message, so at its longest it is capped at the text body size.
_TEXT_BODY_MAX_CHARS = 4096


def _form_wording(send: ChannelDelivery | ChannelNotification) -> FormWording | None:
    """The send's ``wording.form`` chapter, or ``None`` when the send carried no form wording."""
    return send.wording.form if send.wording is not None else None


def _guard_open_label(label: str | None) -> None:
    """Refuse a caller ``wording.form.open`` over Meta's ``flow_cta`` cap, before any store or send.

    A label the chat button cannot carry is a permanent input refusal (:class:`ChannelInputError`),
    never truncated and never retried.
    """
    if label is not None and len(label) > _OPEN_LABEL_MAX_CHARS:
        raise ChannelInputError(
            f"form open-button label is {len(label)} characters; WhatsApp caps the flow button "
            f"(flow_cta) at {_OPEN_LABEL_MAX_CHARS} characters"
        )


def form_field_words(form: FormWording | None, member: Literal["invalid", "required"]) -> dict[str, str]:
    """The caller's per-field ``wording.form.fields[<name>].<member>`` sentences, by property name.

    ``invalid`` words a value that breaks its field's shape, ``required`` a missing value. Every door
    that builds a form's Flow or its endpoint sidecar reads them here: the two sends pass the send's
    form chapter, the door-rejection re-send the stored one.
    """
    if form is None:
        return {}
    sentences = {name: getattr(words, member) for name, words in form.fields.items()}
    return {name: sentence for name, sentence in sentences.items() if sentence is not None}


def form_boolean_words(form: FormWording | None) -> dict[str, tuple[str, str]]:
    """The caller's ``(true_label, false_label)`` words for each boolean field that sets at least one.

    The Flow's review readback bakes them in; an unset side takes the builder's default word.
    """
    if form is None:
        return {}
    return {
        name: (words.true_label or TRUE_LABEL, words.false_label or FALSE_LABEL)
        for name, words in form.fields.items()
        if words.true_label is not None or words.false_label is not None
    }


def _guard_field_sentences(
    schema: dict[str, Any],
    option_fields: set[str],
    member: Literal["invalid", "required"],
    sentences: dict[str, str],
) -> None:
    """Refuse a caller per-field sentence over Meta's ``error-message`` cap for its field's control, up front.

    The data endpoint shows an ``invalid`` or ``required`` sentence in the failing field's
    ``error-message``, which Meta caps per control
    (:data:`~tai42_channel_whatsapp.flows_shapes.ERROR_MESSAGE_MAX_CHARS` — 30 characters on a text
    input or text area, 80 on a calendar or choice control). A sentence over its field's cap is a
    permanent input refusal (:class:`ChannelInputError`) naming the field, the member and the cap,
    checked before any store or send — never truncated. A field drawn without an ``error-message``
    (an opt-in, a chip grid) shows its sentence only in the screen's error line, which takes no cap here.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    names = component_names(properties)
    for name, sentence in sentences.items():
        prop = properties.get(name)
        if not isinstance(prop, dict):
            continue
        control = field_control(name, prop, False, option_fields, names)["type"]
        cap = ERROR_MESSAGE_MAX_CHARS.get(control)
        if cap is not None and len(sentence) > cap:
            raise ChannelInputError(
                f"wording.form.fields[{name!r}].{member} is {len(sentence)} characters; WhatsApp caps the error "
                f"message of a {control} at {cap}"
            )


def _guard_reply_texts(texts: ResolvedReplyTexts) -> None:
    """Refuse, up front, a form ask whose refusal the conversation's own texts could not fit in a message.

    A refused form answer is re-asked with a fresh Flow whose body is ``answer_rejected``, or closed with a text
    message of ``answer_rejected_final``, the reason in every ``{reason}``. The door's line is bounded at
    ``DOOR_REJECTION_MAX_CHARS``, so the text that stands where it gave none takes the same bound, and each
    refusal at its longest must fit Meta's cap on its message. One that does not is a permanent input refusal
    (:class:`ChannelInputError`), checked at deliver: at inbound time nothing can recover the message.
    """
    for code in ("no_reason_retry", "no_reason_final"):
        if (length := len(texts.text(code))) > DOOR_REJECTION_MAX_CHARS:
            raise ChannelInputError(
                f"the route's reply text {code!r} is {length} characters; it stands for the reason of a refused "
                f"form answer, which this channel bounds at {DOOR_REJECTION_MAX_CHARS}"
            )
    longest_reason = "x" * DOOR_REJECTION_MAX_CHARS
    for code, cap in (("answer_rejected", FLOW_BODY_MAX_CHARS), ("answer_rejected_final", _TEXT_BODY_MAX_CHARS)):
        if (length := len(texts.text(code, reason=longest_reason))) > cap:
            raise ChannelInputError(
                f"the route's reply text {code!r} expands to up to {length} characters once each {{reason}} is "
                f"filled (up to {DOOR_REJECTION_MAX_CHARS} characters each); WhatsApp caps its message at {cap}"
            )


def _guard_control_texts(texts: ResolvedReplyTexts) -> None:
    """Refuse, up front, an endpoint-driven form whose controls the conversation's own texts could not fit.

    The data endpoint shows a ``control_*`` reply in a failing field's ``error-message``. One over
    :data:`~tai42_channel_whatsapp.control_texts.CONTROL_TEXT_MAX_CHARS` is a permanent input refusal
    (:class:`ChannelInputError`), as a sender's sentence over its control's cap is.
    """
    for declaration in CONTROL_REPLY_TEXTS:
        if (length := len(texts.text(declaration.code))) > CONTROL_TEXT_MAX_CHARS:
            raise ChannelInputError(
                f"the route's reply text {declaration.code!r} is {length} characters; WhatsApp caps the error "
                f"message of a form's control at {CONTROL_TEXT_MAX_CHARS}"
            )


def _reverse_payload_labels(schema: dict[str, Any]) -> dict[str, str]:
    """The completion-payload-label → schema-key reverse map for a form schema.

    Inverts :func:`payload_labels` (schema key → human-readable payload label) — the single
    mapping definition both send paths, the re-send and the inbound decode share. The label
    map is injective, so the inversion is lossless. Stored on the pending record and the
    notify sidecar so the reply decode reads the map, never re-derives it.
    """
    return {label: key for key, label in payload_labels(schema["properties"]).items()}


def _form_pages_list(send: ChannelDelivery | ChannelNotification) -> list[dict[str, Any]] | None:
    """The form's step layout as plain JSON, or ``None`` when the send carried one page.

    Each page is ``{"title", "elements", "kind"}`` — the ordered elements (each field and each
    display block, heading/body/image, static or slotted) and the input/review kind, so the
    renderer draws every element in its place and a review screen. Shared by the form
    ask and the ask-less form notification, whose ``pages`` field is the identical shape.
    """
    if send.pages is None:
        return None
    return [
        {
            "title": page.title,
            "elements": [element.model_dump(exclude_none=True) for element in page.elements],
            "kind": page.kind,
            **({"button_label": page.button_label} if page.button_label is not None else {}),
        }
        for page in send.pages
    ]


def _reactions_dict(reactions: FormReactions | None) -> dict[str, Any] | None:
    """The form's reaction triggers as plain JSON, or ``None`` when the form does not react.

    A reactions block with no trigger (no field change, page advance, or submit) is a static
    form, so it yields ``None`` — the Flow stays the navigate (endpoint-less) Flow.
    """
    if reactions is None or not reactions.has_trigger():
        return None
    return {
        "field_changed": list(reactions.field_changed),
        "page_advanced": list(reactions.page_advanced),
        "submitted": reactions.submitted,
        "choices": list(reactions.choices),
    }


def _require_data_endpoint() -> str:
    """The data-endpoint URI an endpoint-driven form publishes against; raise loudly when it cannot be served.

    An endpoint-driven form (one that reacts, carries a shape no Meta control checks natively, or
    draws a field per case) CANNOT publish or be served without the business private key (to
    decrypt the endpoint's requests) and the deployment's public address (the endpoint URI on the
    Flow is derived from it, so Meta routes data-exchange back here). Either unset is refused loudly —
    never a silent fall back to a static flow that would let a broken shape leave the form or leave a
    per-case answer unread.
    """
    require_delivery_secret(whatsapp_settings().flow_private_key, "CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY")
    return door_address("/flow-data")


def _form_values_and_options(
    send: ChannelDelivery | ChannelNotification,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """The form's per-send ``values`` and ``options`` as plain JSON.

    Each option is ``{"value", "label"?, "description"?}`` (``label`` and the second-line
    ``description`` each omitted when absent). Empty when the send carried no data.
    Shared by the form ask and the ask-less form notification, whose ``data`` field is
    the identical shape.
    """
    if send.data is None:
        return {}, {}
    options: dict[str, list[dict[str, Any]]] = {}
    for name, choices in send.data.options.items():
        options[name] = [
            {
                "value": choice.value,
                **({"label": choice.label} if choice.label is not None else {}),
                **({"description": choice.description} if choice.description is not None else {}),
            }
            for choice in choices
        ]
    return dict(send.data.values), options


async def send_form_ask_flow(
    number: SendingNumber,
    to: str,
    body_text: str,
    token: AskFormToken,
    schema: dict[str, Any],
    pages: list[dict[str, Any]] | None,
    values: dict[str, Any],
    options: dict[str, list[dict[str, Any]]],
    reactions: dict[str, Any] | None = None,
    open_label: str | None = None,
    form_title: str | None = None,
    form_submit: str | None = None,
    field_invalid: dict[str, str] | None = None,
    boolean_words: dict[str, tuple[str, str]] | None = None,
) -> SentMessage:
    """Build, resolve and send a form ask's Flow from ``number``; return its :class:`SentMessage`.

    The ONE sender for a form ask's Flow: the first send and every door-rejection
    re-send call it with the same inputs the pending record holds, so the re-send
    resolves the SAME published Flow through the same Flow identity — found on the WABA
    by name, else re-created, if the cache was lost, never raising a stale-lookup miss —
    and navigates to the entry screen with the same prefill and option lists the first
    send carried. An endpoint-driven form (``reactions`` declared, a shape no Meta control checks
    natively, or a field drawn per case — :func:`~tai42_channel_whatsapp.flows.form_needs_endpoint`)
    publishes the Flow against the channel's data endpoint; the endpoint-driven flow and the
    endpoint URI fold into the Flow identity, so its published Flow is distinct from a static one and from one bound
    to another endpoint. ``field_invalid`` is the caller's per-field ``invalid`` sentence (the
    helper text a native pattern field without a second line shows); ``boolean_words`` the caller's
    words a review page reads a boolean back with (Flow JSON, so they re-key). Every image ``src``
    on ``pages`` is picture data already: the first send embeds each picture link and stored-media
    reference before it reserves, so a re-send draws the picture data kept on the pending ask and
    fetches or reads nothing.

    ``open_label`` is the caller's text for the chat button that opens the Flow, drawn as the
    message ``flow_cta`` (not Flow JSON, so it never re-keys the Flow); ``form_title`` is the
    caller's screen title and ``form_submit`` the caller's terminal-button label for a page-less
    form (both Flow JSON, so they DO re-key). The re-send passes the stored values of all three, so
    the correction message draws the same button, title and submit label.
    """
    flow_json, schema_hash = build_form_flow(
        schema,
        pages,
        set(options),
        reactions,
        form_title,
        form_submit,
        field_invalid=field_invalid,
        boolean_words=boolean_words,
        named_options=named_option_fields(schema.get("properties") or {}, options),
    )
    flow_data = build_flow_data(schema, values, options, pages, reactions=reactions)
    endpoint = form_needs_endpoint(schema, pages, set(options), reactions)
    endpoint_uri = _require_data_endpoint() if endpoint else None
    flow_id = await resolve_flow_id(number, schema_hash, flow_json, endpoint_uri)
    return await send_flow(
        number,
        to=to,
        body_text=body_text,
        flow_id=flow_id,
        flow_token=token.wire,
        screen=FORM_ENTRY_SCREEN,
        data=flow_data,
        open_label=open_label,
    )


async def deliver_form(number: SendingNumber, address: str, to: str, delivery: ChannelDelivery) -> SentMessage:
    """Deliver a form ask as a WhatsApp Flow (Tier-2: reserve BEFORE send); return the Flow message.

    The question is kept under ``address``, the person's canonical address, and the Flow goes to
    ``to``, the recipient as the caller gave it.

    The Flow (one screen per page) is built and validated BEFORE any work with WhatsApp and
    before any picture is fetched or read — an unsupported schema, an unmappable per-send option,
    or an unknown page field raises here, before the pictures, the reservation, or a send. The reservation
    carries the answer schema (so an inbound
    Flow response is coerced to its types), the question text (so a door-rejected answer
    is re-asked), the per-send pages/values/options (so a re-send reproduces the same
    Flow) and the payload-label reverse map (so the reply's label-keyed answers map
    back to the schema keys), and the Flow's token carries the ``interaction_id`` that correlates the
    completed form. The published Flow is keyed by the ``(schema, pages, option_fields)``
    triple (a slotted display block's own content and a date bound's value apart), the emitted shape (the option-bearing
    fields decide which string properties render as dropdowns) and the data-endpoint URI, and REUSED across sends
    (found on the WABA by name, else created, and cached under the WABA id); the prefilled values and
    per-send option lists ride the send's ``flow_action_payload.data`` (a dynamic
    data-source), never a new Flow. An ENDPOINT-DRIVEN form (one carrying ``reactions`` triggers
    or a shape no Meta control checks natively) publishes the Flow endpoint-driven and refuses
    loudly, before any reservation, when the data endpoint cannot be served
    (:func:`_require_data_endpoint`); its :class:`~tai42_channel_whatsapp.endpoint_form_sidecar.EndpointForm`
    (schema, pages, reactions, option fields, the caller's ``invalid`` and ``required`` sentences)
    is cached under the ``interaction_id`` so the data endpoint can check its steps. A caller
    ``invalid`` or ``required`` sentence over its control's ``error-message`` cap, and a reply text of
    the conversation too long for its place (:func:`_guard_reply_texts`, :func:`_guard_control_texts`),
    are refused before any reservation. Once the Flow builds, an image block's ``http(s)`` link is
    fetched, and its stored-media reference read, and embedded
    (:func:`~tai42_channel_whatsapp.flow_pictures.embed_page_pictures`): a picture that cannot be
    fetched, found, read or drawn refuses the send before any reservation. The send's data is then
    measured (:func:`~tai42_channel_whatsapp.flows_data_budget.require_screen_data_fits`): the data
    of a form with picture slots, or of an endpoint-driven form, over its budget refuses the send
    before any reservation. The reservation stores the embedded pages and the endpoint sidecar none
    of the pictures. The send goes through the one sender :func:`send_form_ask_flow`; a failure
    writing the sidecar, resolving the Flow or sending releases the reservation, drops the sidecar
    and raises — never a fallback format.
    """
    if delivery.schema is None:
        raise ChannelDeliveryError(f"form delivery {delivery.interaction_id} is missing its schema")
    pages = _form_pages_list(delivery)
    values, options = _form_values_and_options(delivery)
    reactions = _reactions_dict(delivery.reactions)
    form = _form_wording(delivery)
    open_label = form.open if form is not None else None
    form_title = form.title if form is not None else None
    form_submit = form.submit if form is not None else None
    # Build + validate before any reservation (raises on an unsupported schema, an
    # unmappable per-send option, an unknown page field, an unrenderable reaction trigger, an
    # over-cap open-button label / footer label / per-field sentence / readback line,
    # an over-cap reply text, a picture that cannot be embedded or form data too large),
    # so an unrenderable send reserves nothing.
    field_invalid = form_field_words(form, "invalid")
    field_required = form_field_words(form, "required")
    boolean_words = form_boolean_words(form)
    _guard_open_label(open_label)
    _guard_field_sentences(delivery.schema, set(options), "invalid", field_invalid)
    _guard_field_sentences(delivery.schema, set(options), "required", field_required)
    build_form_flow(
        delivery.schema,
        pages,
        set(options),
        reactions,
        form_title,
        form_submit,
        field_invalid=field_invalid,
        boolean_words=boolean_words,
        named_options=named_option_fields(delivery.schema.get("properties") or {}, options),
    )
    endpoint = form_needs_endpoint(delivery.schema, pages, set(options), reactions)
    texts = await conversation_texts(number.phone_number_id, address)
    _guard_reply_texts(texts)
    if endpoint:
        _guard_control_texts(texts)
    # Only a form this channel can render has its pictures fetched. Picture links and stored-media
    # references become embedded picture data here, so the pending ask stores what every re-send
    # draws and a picture that cannot be fetched, found or read refuses the send before anything is
    # reserved.
    pages = await embed_page_pictures(pages)
    flow_data = build_flow_data(delivery.schema, values, options, pages, reactions=reactions)
    require_screen_data_fits(pages, flow_data, endpoint=endpoint)
    # An endpoint-driven form cannot publish or be served without its data endpoint —
    # refuse loudly up front (never a silent fall back to a static flow).
    if endpoint:
        _require_data_endpoint()

    await reserve_pending(
        phone_number_id=number.phone_number_id,
        wa_id=address,
        callback_url=delivery.callback_url,
        timeout_at=delivery.timeout_at,
        interaction_id=delivery.interaction_id,
        schema=delivery.schema,
        question=delivery.question,
        form_pages=pages,
        form_values=values,
        form_options=options,
        form_names=_reverse_payload_labels(delivery.schema),
        form_reactions=reactions,
        on_mismatch=delivery.on_mismatch,
        wording=delivery.wording,
    )
    try:
        # An endpoint-driven form's data endpoint recovers its schema and inputs from this sidecar
        # by the interaction id the flow token carries; it expires with the ask's own deadline.
        if endpoint:
            endpoint_form = EndpointForm(
                schema=delivery.schema,
                pages=pages_without_picture_content(pages),
                reactions=reactions,
                option_fields=sorted(options),
                invalid=field_invalid,
                required=field_required,
            )
            await cache_endpoint_form(delivery.interaction_id, endpoint_form, delivery.timeout_at)
        sent = await send_form_ask_flow(
            number,
            to=to,
            body_text=delivery.question,
            token=AskFormToken(number.phone_number_id, address, delivery.interaction_id),
            schema=delivery.schema,
            pages=pages,
            values=values,
            options=options,
            reactions=reactions,
            open_label=open_label,
            form_title=form_title,
            form_submit=form_submit,
            field_invalid=field_invalid,
            boolean_words=boolean_words,
        )
    except Exception:
        # Any sidecar-write/create/publish/store/send failure frees the pair instead of holding it
        # until its TTL, and drops the sidecar (the id is this ask's own, so no other ask's entry
        # is touched; a missing one is a no-op); the original error then propagates.
        try:
            await release_pending(phone_number_id=number.phone_number_id, wa_id=address)
        finally:
            if endpoint:
                await drop_endpoint_form(delivery.interaction_id)
        raise
    return sent


async def send_form_notification(
    number: SendingNumber, address: str, to: str, notification: ChannelNotification
) -> list[SentMessage]:
    """Send an ask-less form notification, returning every :class:`SentMessage` in send order.

    ``address`` is the person's canonical address, which the form's token carries; the messages go to
    ``to``, the recipient as the caller gave it.

    Any display media rides as the standard prelude (the ``link`` items as one
    text line-block, each ``image`` as its own message), then any ``location`` as its
    pin, then the Flow message LAST — the actionable prompt stays at the foot of the
    chat; each is sent once the medium reports the one before it delivered. The Flow is
    resolved exactly like a form ask's (one published Flow per answer
    schema, found on the WABA by name, else created, and cached under the WABA id),
    and the answer schema itself (with its
    payload-label reverse map) is cached beside
    the flow id — the submission's reply carries only the schema hash inside its
    flow token, so that sidecar is the ONLY place the inbound side can recover the
    schema and map to decode and coerce the values (see :func:`cache_flow_form`). NO correlation is
    reserved: the token, a kind of its own that names the schema's hash, routes the reply, not the
    pair, so any number of forms
    may be outstanding and a pending ask on the same pair is never touched.

    An ENDPOINT-DRIVEN form (one carrying a shape no Meta control checks natively) publishes
    against the data endpoint, which reads this sidecar's pages and option fields to check each
    step; the caller's ``invalid`` and ``required`` sentences ride the send data as ``__invalid`` /
    ``__required`` carriers (the sidecar is per schema hash, never per send). It refuses loudly, before any send,
    when the data endpoint cannot be served, and a caller ``invalid`` or ``required``
    sentence over its control's ``error-message`` cap, or a control's reply text of the conversation
    over its own (:func:`_guard_control_texts`), is refused before any send too. The Flow is
    built from the pages as given first, so a form this channel cannot render is refused before
    any picture is fetched; then an image block's ``http(s)`` link is fetched, and its stored-media
    reference read, and embedded, and the Flow sent is built from the embedded pages. A picture
    that cannot be fetched, found, read or drawn, or send data over its budget (a form with
    picture slots or an endpoint-driven form,
    :func:`~tai42_channel_whatsapp.flows_data_budget.require_screen_data_fits`), sends nothing,
    the media prelude included.

    A caller-set ``form_tag`` rides the token as its last segment when set — its charset
    excludes ``:`` so it stays one segment. It NEVER enters the published Flow artefact, the schema hash, the
    cached flow id or the send's data, so it triggers no republish and leaves the artefact
    recipient-data-free; the reply side reads it straight back off the returned token.
    """
    if notification.schema is None:  # dispatch guard; notify() branches on the field
        raise ChannelDeliveryError("form notification is missing its schema")
    # Mirror the form ask: the per-send Flow (one screen per page) and its prefill/option
    # data are built and validated BEFORE any work with WhatsApp, and the send navigates to the
    # entry screen injecting that data — so an ask-less form opens already filled in. The
    # published Flow is keyed by the ``(schema, pages, option_fields)`` triple (a slotted display
    # block's own content and a date bound's value apart) and reused across sends; the prefilled
    # values, the per-send option lists, the slots' start values and the date bound values ride the
    # send's data.
    pages = _form_pages_list(notification)
    values, options = _form_values_and_options(notification)
    form = _form_wording(notification)
    open_label = form.open if form is not None else None
    form_title = form.title if form is not None else None
    form_submit = form.submit if form is not None else None
    field_invalid = form_field_words(form, "invalid")
    field_required = form_field_words(form, "required")
    _guard_open_label(open_label)
    _guard_field_sentences(notification.schema, set(options), "invalid", field_invalid)
    _guard_field_sentences(notification.schema, set(options), "required", field_required)
    endpoint = form_needs_endpoint(notification.schema, pages, set(options))
    if endpoint:
        _guard_control_texts(await conversation_texts(number.phone_number_id, address))
    build_flow = partial(
        build_form_flow,
        notification.schema,
        option_fields=set(options),
        form_title=form_title,
        form_submit=form_submit,
        field_invalid=field_invalid,
        askless=True,
        boolean_words=form_boolean_words(form),
        named_options=named_option_fields(notification.schema.get("properties") or {}, options),
    )
    # The Flow is built from the pages as given first, so a form this channel cannot render is
    # refused before any picture is fetched; the Flow sent draws the embedded pictures.
    build_flow(pages=pages)
    pages = await embed_page_pictures(pages)
    flow_json, schema_hash = build_flow(pages=pages)
    flow_data = build_flow_data(
        notification.schema,
        values,
        options,
        pages,
        field_invalid=field_invalid,
        askless=True,
        field_required=field_required,
    )
    require_screen_data_fits(pages, flow_data, endpoint=endpoint)
    endpoint_uri = _require_data_endpoint() if endpoint else None

    sent = await send_media_prelude(number, to, list(notification.media or []))
    if notification.location is not None:
        await send_location_part(number, to, notification.location, sent)
    flow_id = await resolve_flow_id(number, schema_hash, flow_json, endpoint_uri)
    # Written beside every flow-id use — the reply side cannot repopulate it. The
    # payload-label reverse map rides with the schema so the reply decodes to schema keys; the
    # pages, option fields and declared date bounds let the data endpoint check an endpoint-driven
    # form's steps. The schema is stored without its date bound values and the pages without the
    # slotted blocks' own content, both of which the hash leaves out and each send carries, so every
    # send under one hash writes one value; the pages are stored without pictures too, which the
    # data endpoint never reads.
    await cache_flow_form(
        schema_hash,
        schema_without_date_bound_values(notification.schema),
        _reverse_payload_labels(notification.schema),
        pages_without_picture_content(pages_without_slot_content(pages)),
        sorted(options),
        form_date_bounds(notification.schema, pages, set(options)),
    )
    token = NoticeFormToken.new(number.phone_number_id, address, schema_hash, notification.form_tag)
    await await_previous_delivery(sent)
    sent.append(
        await send_flow(
            number,
            to=to,
            body_text=notification.message,
            flow_id=flow_id,
            flow_token=token.wire,
            screen=FORM_ENTRY_SCREEN,
            data=flow_data,
            open_label=open_label,
        )
    )
    return sent
