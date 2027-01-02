"""Outbound WhatsApp (Meta Graph) send.

One endpoint: ``POST {api}/{phone_number_id}/messages``, Bearer auth, JSON body,
via the kit's pooled ``HttpxClient``. Exactly ONE send attempt per message — no
loop here; the raised ``ChannelDeliveryError`` carries ``retryable`` (and Meta's
``Retry-After`` when it sent one) so the central caller decides. Any failure
raises ``ChannelDeliveryError``.

One builder per message shape (text; interactive buttons / list / cta_url; image,
document, video, audio, location; template; flow; reaction) assembles the payload and hands
it to the single ``_post`` send seam (auth, transport, error mapping, wamid
extraction); each returns the send's :class:`SentMessage`: its ``wamid``
(``messages[0].id``) and the recipient as Meta echoes them. The
interactive builders take an optional pre-built media ``header`` and text
``footer``; the template builder maps the template's named components
(``header_media`` / ``body_parameters`` / ``buttons``). The send seam's auth, transport and
error policy is :func:`~tai42_channel_whatsapp.connection.graph_call`, which the Flow asset
wrappers (:mod:`tai42_channel_whatsapp.flow_assets`) and :func:`mark_read` share.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from tai42_contract.channels import (
    ChannelDeliveryError,
    ChannelInputError,
    ChannelTemplate,
    SendOutcome,
)
from tai42_contract.interactions.models import MediaItem, MediaKind

from tai42_channel_whatsapp.connection import SendingNumber, graph_call
from tai42_channel_whatsapp.graph import GraphRefusedError
from tai42_channel_whatsapp.settings import whatsapp_settings
from tai42_channel_whatsapp.template_params import (
    QuickReplyButtonParam,
    TemplateButtonParam,
    parse_template_parameters,
)

# Meta's ``error.code`` for a request with an invalid parameter value.
_INVALID_VALUE_CODE = 131009

# Meta's business-scoped user id, which names a person whose number it withholds.
_VENDOR_ID = re.compile(r"[A-Za-z]{2}\.[A-Za-z0-9]{1,128}")


def is_vendor_id(recipient: str) -> bool:
    """Whether ``recipient`` is Meta's id of a person rather than a phone number."""
    return _VENDOR_ID.fullmatch(recipient) is not None


class SentMessage(NamedTuple):
    """One message the Cloud API accepted: its ``wamid`` and the ``wa_id`` it went to.

    ``wa_id`` is the recipient as Meta echoes them, the same value an inbound message from them
    names its sender by: their number in Meta's spelling, which may differ from the one the send
    named, or Meta's id of them for a send to that id.
    """

    wamid: str
    wa_id: str


def send_outcome(number: SendingNumber, sent: list[SentMessage]) -> SendOutcome:
    """The :class:`SendOutcome` of the messages ``sent`` from ``number``, in send order.

    The address is the first message's ``wa_id``, the ``client_address`` an inbound message
    from that recipient carries. Raises :class:`ChannelDeliveryError` when nothing was sent.
    """
    if not sent:
        raise ChannelDeliveryError("WhatsApp send produced no message")
    return SendOutcome(
        our_identity=number.phone_number_id,
        address=sent[0].wa_id,
        message_ids=[message.wamid for message in sent],
    )


async def _post(number: SendingNumber, to: str, payload: dict[str, object]) -> SentMessage:
    """Send one already-built message ``payload`` from ``number`` to ``to``; return its :class:`SentMessage`.

    A phone number goes out in ``to`` as given and is echoed in ``contacts[0].wa_id``; Meta's id of a
    person goes out in ``recipient`` and is echoed in ``contacts[0].user_id``. The send seam for every
    message shape. Raises ``ChannelDeliveryError`` on the ``send_request`` failure modes or a 2xx that
    carries no message id or no echoed recipient.
    """
    url = f"{whatsapp_settings().api_base_url}/{number.phone_number_id}/messages"
    addressee, echoed = ("recipient", "user_id") if is_vendor_id(to) else ("to", "wa_id")
    response = await graph_call(
        number,
        url,
        {"messaging_product": "whatsapp", addressee: to, **payload},
        asked=f"the {payload['type']} message",
    )
    body = response.json()
    messages = body.get("messages") or []
    if not messages or not messages[0].get("id"):
        raise ChannelDeliveryError("WhatsApp accepted the send but returned no message id")
    contacts = body.get("contacts") or []
    contact = contacts[0] if isinstance(contacts, list) and contacts else None
    wa_id = contact.get(echoed) if isinstance(contact, dict) else None
    if not isinstance(wa_id, str) or not wa_id:
        raise ChannelDeliveryError(f"WhatsApp accepted the send ({messages[0]['id']}) but returned no contact {echoed}")
    return SentMessage(wamid=messages[0]["id"], wa_id=wa_id)


async def _post_receipt(number: SendingNumber, wamid: str, extra: dict[str, object]) -> None:
    """Mark inbound ``wamid`` read, with the ``extra`` keys of the body.

    Meta answers ``{"success": true}`` with no ``messages[].id``, so the answer is discarded and
    :func:`_post`, which demands a message id, does not serve here.
    """
    url = f"{whatsapp_settings().api_base_url}/{number.phone_number_id}/messages"
    await graph_call(
        number,
        url,
        {"messaging_product": "whatsapp", "status": "read", "message_id": wamid, **extra},
        asked="the read receipt",
    )


async def mark_read(number: SendingNumber, wamid: str) -> None:
    """Mark inbound ``wamid`` read (the read receipt only, no typing indicator).

    Raises ``ChannelDeliveryError`` on the ``send_request`` failure modes.
    """
    await _post_receipt(number, wamid, {})


async def mark_read_typing(number: SendingNumber, wamid: str) -> None:
    """Mark inbound ``wamid`` read and show a typing indicator to its sender.

    Re-marking read is idempotent, so a repeat refreshes the indicator, which Meta dismisses
    after 25 s or on the reply. Raises ``ChannelDeliveryError`` on the ``send_request`` failure modes.
    """
    await _post_receipt(number, wamid, {"typing_indicator": {"type": "text"}})


async def send_message(number: SendingNumber, to: str, body: str) -> SentMessage:
    """Send one WhatsApp text message; return its :class:`SentMessage`."""
    payload = {"type": "text", "text": {"body": body}}
    return await _post(number, to, payload)


def header_object(header: MediaItem) -> dict[str, Any]:
    """The ``interactive.header`` object for a media header, per the Cloud API.

    A header carries a single ``image``/``video``/``document`` object (a ``document`` may
    add a ``filename``). WhatsApp interactive headers support text/image/video/document
    ONLY — an ``audio`` header has no representation here, so the caller sends the audio as
    its own message ahead of the interactive instead of reaching this builder (a ``link``
    is never a header by contract).
    """
    if header.kind is MediaKind.IMAGE:
        return {"type": "image", "image": {"link": header.url}}
    if header.kind is MediaKind.VIDEO:
        return {"type": "video", "video": {"link": header.url}}
    if header.kind is MediaKind.DOCUMENT:
        document: dict[str, str] = {"link": header.url}
        if header.filename:
            document["filename"] = header.filename
        return {"type": "document", "document": document}
    raise ChannelInputError(f"WhatsApp interactive header cannot carry {header.kind.value} media")


async def _post_interactive(
    number: SendingNumber,
    to: str,
    interactive: dict[str, Any],
    *,
    header: dict[str, Any] | None = None,
    footer: str | None = None,
) -> SentMessage:
    """Send ``interactive`` with an optional media ``header`` and text ``footer``; return its :class:`SentMessage`.

    Each key is added only when set.
    """
    if header is not None:
        interactive["header"] = header
    if footer:
        interactive["footer"] = {"text": footer}
    return await _post(number, to, {"type": "interactive", "interactive": interactive})


async def send_interactive_buttons(
    number: SendingNumber,
    to: str,
    body: str,
    buttons: list[tuple[str, str]],
    *,
    header: dict[str, Any] | None = None,
    footer: str | None = None,
) -> SentMessage:
    """Send an interactive reply-buttons message; return its :class:`SentMessage`.

    ``buttons`` is a list of ``(id, title)`` pairs — each becomes a tappable reply
    button whose id the inbound webhook echoes back. ``header`` is an optional pre-built
    media-header object (:func:`header_object`) and ``footer`` an optional trailing line.
    """
    replies = [{"type": "reply", "reply": {"id": bid, "title": title}} for bid, title in buttons]
    interactive = {"type": "button", "body": {"text": body}, "action": {"buttons": replies}}
    return await _post_interactive(number, to, interactive, header=header, footer=footer)


async def send_interactive_list(
    number: SendingNumber,
    to: str,
    body: str,
    button_text: str,
    sections: list[dict[str, Any]],
    *,
    footer: str | None = None,
) -> SentMessage:
    """Send an interactive list message; return its :class:`SentMessage`.

    ``button_text`` labels the list-opening button; ``sections`` is the Cloud-API
    ``action.sections`` array — one or more ``{title?, rows: [{id, title, description?}]}``
    groups, each row a selectable entry whose id the inbound webhook echoes back and whose
    optional ``description`` renders as the row's secondary line. ``footer`` is the optional
    trailing line. A list takes no media header.
    """
    action = {"button": button_text, "sections": sections}
    return await _post_interactive(
        number, to, {"type": "list", "body": {"text": body}, "action": action}, footer=footer
    )


async def send_interactive_cta_url(
    number: SendingNumber,
    to: str,
    body: str,
    display_text: str,
    url: str,
    *,
    header: dict[str, Any] | None = None,
    footer: str | None = None,
) -> SentMessage:
    """Send an interactive call-to-action URL message (one URL button); return its :class:`SentMessage`.

    The Cloud API's ``cta_url`` interactive carries exactly ONE URL button
    (``action.parameters = {display_text, url}``) — the single-link-option mapping; a tap
    OPENS the url and submits nothing. ``header``/``footer`` are the optional enhancements.
    """
    action = {"name": "cta_url", "parameters": {"display_text": display_text, "url": url}}
    interactive = {"type": "cta_url", "body": {"text": body}, "action": action}
    return await _post_interactive(number, to, interactive, header=header, footer=footer)


async def _post_media(
    number: SendingNumber, to: str, kind: MediaKind, link: str, caption: str | None, filename: str | None = None
) -> SentMessage:
    """Send one link-sourced media message; ``caption`` and ``filename`` are added only when set."""
    media = {"link": link}
    if caption:
        media["caption"] = caption
    if filename:
        media["filename"] = filename
    return await _post(number, to, {"type": kind.value, kind.value: media})


async def send_image(number: SendingNumber, to: str, link: str, caption: str | None) -> SentMessage:
    """Send a link-sourced image message; return its :class:`SentMessage`.

    ``link`` must be a public https URL (Meta fetches it) — a ``data:`` URI is
    rejected upstream at the channel, never handed here.
    """
    return await _post_media(number, to, MediaKind.IMAGE, link, caption)


async def send_document(
    number: SendingNumber, to: str, link: str, caption: str | None, filename: str | None
) -> SentMessage:
    """Send a link-sourced document message; return its :class:`SentMessage`.

    ``filename`` is the display name WhatsApp shows for the download (per the Cloud API's
    ``document`` object); ``caption`` an optional label.
    """
    return await _post_media(number, to, MediaKind.DOCUMENT, link, caption, filename)


async def send_video(number: SendingNumber, to: str, link: str, caption: str | None) -> SentMessage:
    """Send a link-sourced video message; return its :class:`SentMessage`. ``caption`` optional."""
    return await _post_media(number, to, MediaKind.VIDEO, link, caption)


async def send_audio(number: SendingNumber, to: str, link: str) -> SentMessage:
    """Send a link-sourced audio message; return its :class:`SentMessage`.

    The Cloud API's ``audio`` object carries no caption or filename — a caption on an
    audio item is dropped at the channel (a pure enhancement the medium cannot render).
    """
    return await _post_media(number, to, MediaKind.AUDIO, link, None)


async def send_location(
    number: SendingNumber, to: str, latitude: float, longitude: float, name: str | None, address: str | None
) -> SentMessage:
    """Send a location message; return its :class:`SentMessage`.

    Maps a :class:`LocationElement` onto the Cloud API's ``location`` object
    (``latitude``/``longitude`` required; ``name``/``address`` added only when set).
    """
    location: dict[str, Any] = {"latitude": latitude, "longitude": longitude}
    if name:
        location["name"] = name
    if address:
        location["address"] = address
    payload = {"type": "location", "location": location}
    return await _post(number, to, payload)


async def send_reaction(number: SendingNumber, to: str, wamid: str, emoji: str) -> SentMessage:
    """Put ``emoji`` on the message ``wamid`` of ``to``'s chat; return the reaction's :class:`SentMessage`.

    Meta's refusal of a value of the request raises ``ChannelInputError`` with Meta's error: the emoji is
    the one value of the request the asker gives, and a message that takes no reaction is refused by a
    later ``failed`` status, not here.
    """
    payload = {"type": "reaction", "reaction": {"message_id": wamid, "emoji": emoji}}
    try:
        return await _post(number, to, payload)
    except GraphRefusedError as refusal:
        if refusal.code == _INVALID_VALUE_CODE:
            raise ChannelInputError(str(refusal)) from refusal
        raise


def _template_header_component(header: MediaItem) -> dict[str, Any]:
    """The template ``header`` component for a media header argument, per the template-message API.

    A single parameter typed by the header's kind — an ``image``, ``video`` or ``document``, the
    kinds :class:`~tai42_channel_whatsapp.template_params.WhatsAppTemplateParameters`
    admits — carrying the media link (a ``document`` may add a ``filename``).
    """
    kind = header.kind.value
    media: dict[str, str] = {"link": header.url}
    if header.kind is MediaKind.DOCUMENT and header.filename:
        media["filename"] = header.filename
    return {"type": "header", "parameters": [{"type": kind, kind: media}]}


def _template_button_component(index: int, button: TemplateButtonParam) -> dict[str, Any]:
    """One template ``button`` component for the i-th button's runtime argument, per the template-message API.

    A ``quick_reply`` carries a ``payload`` parameter, a ``url`` carries a ``text``
    parameter (the dynamic suffix substituted into the button's pre-approved URL).
    """
    if isinstance(button, QuickReplyButtonParam):
        return {
            "type": "button",
            "sub_type": "quick_reply",
            "index": str(index),
            "parameters": [{"type": "payload", "payload": button.payload}],
        }
    return {
        "type": "button",
        "sub_type": "url",
        "index": str(index),
        "parameters": [{"type": "text", "text": button.url_parameter}],
    }


async def send_template(number: SendingNumber, to: str, template: ChannelTemplate) -> SentMessage:
    """Send a pre-approved template message; return its :class:`SentMessage`.

    The template's opaque ``parameters`` are parsed into this channel's own
    :class:`~tai42_channel_whatsapp.template_params.WhatsAppTemplateParameters` (raising
    ``ChannelInputError`` on a shape this channel could not map) and mapped onto the Cloud API
    template-message ``components`` array: a ``header`` component for ``header_media``
    (image/video/document), a ``body`` component whose ordered ``text`` parameters fill the body
    placeholders from ``body_parameters``, and one ``button`` component per ``buttons`` entry (a
    quick-reply ``payload`` or a url ``text`` suffix, positional by index). A template with no
    runtime arguments sends with no ``components`` key.
    """
    try:
        params = parse_template_parameters(template.parameters)
    except ValueError as exc:
        raise ChannelInputError(f"WhatsApp template {template.name!r} parameters are not renderable: {exc}") from exc
    components: list[dict[str, Any]] = []
    if params.header_media is not None:
        components.append(_template_header_component(params.header_media))
    if params.body_parameters:
        components.append(
            {"type": "body", "parameters": [{"type": "text", "text": value} for value in params.body_parameters]}
        )
    components.extend(_template_button_component(index, button) for index, button in enumerate(params.buttons))
    template_obj: dict[str, object] = {"name": template.name, "language": {"code": template.language}}
    if components:
        template_obj["components"] = components
    payload = {"type": "template", "template": template_obj}
    return await _post(number, to, payload)


# The default label on the chat button that OPENS a Flow, made explicit; the caller's own
# ``wording.form.open`` overrides it per send.
_OPEN_LABEL = "Fill form"


async def send_flow(
    number: SendingNumber,
    to: str,
    body_text: str,
    flow_id: str,
    flow_token: str,
    screen: str,
    data: dict[str, Any],
    open_label: str | None = None,
) -> SentMessage:
    """Send an interactive Flow message opening the published ``flow_id``; return its :class:`SentMessage`.

    ``flow_token`` correlates the completed form back to its origin
    (:mod:`~tai42_channel_whatsapp.flow_token`). The send navigates to ``screen`` (the
    flow's entry screen); the human fills it and the completed payload returns
    inbound as an ``nfm_reply`` carrying this token.

    ``data`` is the per-send ``flow_action_payload.data`` — the prefilled values and
    the dynamic option data-sources the entry screen reads; the builder always emits
    a ``data`` model, so every caller passes it.

    ``open_label`` is the caller's text for the chat button that opens the Flow (the
    sender's own words); absent, the generic :data:`_OPEN_LABEL` is drawn. It is a
    MESSAGE parameter (``flow_cta``), never part of the Flow JSON, so it never re-keys
    the published Flow.
    """
    flow_action_payload: dict[str, Any] = {"screen": screen, "data": data}
    payload = {
        "type": "interactive",
        "interactive": {
            "type": "flow",
            "body": {"text": body_text},
            "action": {
                "name": "flow",
                "parameters": {
                    "flow_message_version": "3",
                    "flow_token": flow_token,
                    "flow_id": flow_id,
                    "flow_cta": open_label if open_label is not None else _OPEN_LABEL,
                    "flow_action": "navigate",
                    "flow_action_payload": flow_action_payload,
                },
            },
        },
    }
    return await _post(number, to, payload)
