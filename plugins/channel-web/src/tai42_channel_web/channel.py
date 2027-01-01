"""The web chat channel: a question, a fire-and-forget agent message, an emoji on the visitor's message.

``deliver``, ``notify`` and ``react_to_message`` each post into a visitor's chat transcript.

Both ends of a web conversation are the SAME anonymous visitor: they send inbound
messages through the public message route and receive agent output on their own SSE
stream. The transcript is keyed by ``(identity, address)`` — the web route identity
and that visitor's id.

``deliver`` and ``notify`` take either addressing shape. A send that carries a
``sender_identity`` (a conversation reply, or an ask or ``notify_user`` send to the
visitor of the web conversation the running turn answers) names the bare visitor id as
``recipient``; a send without one (an ask or ``notify_user`` send outside any
conversation) names its target as ``recipient = "<identity>:<visitor-id>"``, split back
into the transcript pair. A
question stores the pair in its pending-question record so the later
``chat.answered`` frame lands on the same stream. A delivered question that ends
anywhere but at this plugin's own answer door reaches ``settle``, which claims the
same record and appends one ``chat.settled`` frame naming the end, so the page
settles the question's card.

This channel advertises media, interactive (options) and form notification support
but no template capability: a template is a vendor construct, so the central
``notify_user`` guard refuses a template send before it reaches here and the
defensive guard below refuses one loudly if it ever arrives. A media or options
notification lands as one durable ``chat.media`` transcript entry the page renders
as a card; a schema notification (an ask-less form) lands as one ``chat.form``
entry the page renders as a fillable card, submittable through the plugin's own
form door by the token the card carries.
"""

from __future__ import annotations

import asyncio
import logging
from typing import ClassVar

from redis.exceptions import RedisError
from tai42_contract.channels import (
    ChannelAddress,
    ChannelAddressError,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelNotification,
    ChannelSettlement,
    LinkOption,
    MessageReaction,
    Option,
    OptionSection,
    ReplyOption,
    SendOutcome,
)
from tai42_contract.conversations import ReplyTextDeclaration
from tai42_contract.interactions.models import (
    DisplayBlock,
    FieldElement,
    FormData,
    FormOption,
    FormPage,
    FormPageElement,
    FormReactions,
    LocationElement,
    MediaItem,
    Wording,
)

from tai42_channel_web.reply_texts import WEB_REPLY_TEXTS
from tai42_channel_web.store.forms import FormRecord, store_form_record
from tai42_channel_web.store.questions import (
    QuestionRecord,
    release_question,
    reserve_question,
)
from tai42_channel_web.store.settlement import settle_question
from tai42_channel_web.store.transcript import (
    append_form,
    append_media,
    append_message,
    append_message_reaction,
    append_question,
    transcript_order,
)
from tai42_channel_web.store.working import append_working

logger = logging.getLogger(__name__)

_NO_RECIPIENT = "no recipient requested and this channel has no default recipient; name the visitor"

# The doors refuse an identity outside this shape, so a send that carried one would
# write a transcript key no visitor's stream can ever read.
_MAX_IDENTITY_CHARS = 256

# Releases still in flight after their ``deliver`` was cancelled. A task with no
# strong reference can be garbage-collected mid-flight, which would leave exactly the
# pinned reservation the shield exists to prevent.
_pending_releases: set[asyncio.Task[None]] = set()

# The only answer format whose widget needs the interaction's callback ticket in the
# transcript frame — the visitor opens that link themselves. Every other format is
# answered by interaction id through this plugin's own door, so the ticket stays
# server-side.
_EXTERNAL_FORMAT = "external"


def _media_frame_item(item: MediaItem) -> dict[str, str]:
    """One media item as its transcript-frame shape.

    ``caption`` and ``filename`` omitted when absent, so there is no empty-value key. ``filename`` rides a
    ``document`` only (the contract refuses it on any other kind), so a reader keys the download label off
    the document card alone.
    """
    entry = {"kind": item.kind.value, "url": item.url}
    if item.caption is not None:
        entry["caption"] = item.caption
    if item.filename is not None:
        entry["filename"] = item.filename
    return entry


def _option_frame_item(option: Option) -> dict[str, str]:
    """One tappable option as its transcript-frame shape, discriminated on ``kind``.

    A :class:`ReplyOption` becomes ``{"kind": "reply", "text", "description"?, "id"?}``
    — a tap submits ``text`` as the visitor's next message and, when the author set an
    ``id``, that id rides the submission as opaque enrichment (``params.reply_id``, the
    same convention every channel keeps). A :class:`LinkOption` becomes
    ``{"kind": "link", "label", "url"}`` — a tap OPENS ``url`` and submits nothing.
    Optional keys are omitted when absent, so there is no empty-value shape.
    """
    if isinstance(option, LinkOption):
        return {"kind": "link", "label": option.label, "url": option.url}
    entry = {"kind": "reply", "text": option.text}
    if option.description is not None:
        entry["description"] = option.description
    if option.id is not None:
        entry["id"] = option.id
    return entry


def _reply_frame_item(reply: ReplyOption) -> dict[str, str]:
    """One sectioned-list row as its frame shape.

    A :class:`ReplyOption` is the only row a section holds (a link is a button, never a list row), so this
    narrows :func:`_option_frame_item` to the reply case.
    """
    return _option_frame_item(reply)


def _section_frame_item(section: OptionSection) -> dict[str, object]:
    """One titled section as its frame shape: ``{"title", "rows": [reply, ...]}``.

    The grouped reply rows the page renders under a section header.
    """
    return {"title": section.title, "rows": [_reply_frame_item(row) for row in section.rows]}


def _form_option_frame_item(option: FormOption) -> dict[str, str]:
    """One per-send form option as its transcript-frame shape: ``{"value", "label"?, "description"?}``.

    ``label`` is omitted when absent (the widget shows the value in its place) and ``description``
    (the option's optional second line, which the widget folds onto the option text) when absent,
    so there is no empty-value key.
    """
    entry = {"value": option.value}
    if option.label is not None:
        entry["label"] = option.label
    if option.description is not None:
        entry["description"] = option.description
    return entry


def _form_data_frame(data: FormData) -> dict[str, object]:
    """A form question's per-send enrichment as its transcript-frame shape: ``{"values", "options"}``.

    The prefilled values verbatim and each property's per-send option list as
    ``{"value", "label"?, "description"?}`` items. The widget prefills the controls from ``values`` and
    renders ``options`` as the field's choices (labels shown, values posted, a description folded onto the
    option text after an em dash).
    """
    return {
        "values": data.values,
        "options": {
            name: [_form_option_frame_item(option) for option in choices] for name, choices in data.options.items()
        },
    }


def _display_block_frame(block: DisplayBlock) -> dict[str, str]:
    """One display block as its transcript-frame shape: ``{"kind", "text"?|"src"?/"alt"?, "slot"?}``.

    Each optional key is omitted when absent (a text block carries no ``src``/``alt``, an
    image no ``text``, a static block no ``slot``), so there is no empty-value key. A
    slotted block's content is the value a reaction fills while the form is open.
    """
    entry: dict[str, str] = {"kind": block.kind}
    if block.text is not None:
        entry["text"] = block.text
    if block.src is not None:
        entry["src"] = block.src
    if block.alt is not None:
        entry["alt"] = block.alt
    if block.slot is not None:
        entry["slot"] = block.slot
    return entry


def _page_element_frame(element: FormPageElement) -> dict[str, str]:
    """One page element as its transcript-frame shape.

    A field frames as ``{"kind": "field", "name"}``, a display block as its display frame.
    """
    if isinstance(element, FieldElement):
        return {"kind": "field", "name": element.name}
    return _display_block_frame(element)


def _form_pages_frame(pages: list[FormPage]) -> list[dict[str, object]]:
    """A form question's step layout as its transcript-frame shape: each page in order.

    Each page is ``{"title", "elements"}`` — its fields and display blocks in drawing order —
    plus its ``kind`` when it is a ``review`` page (the default ``input`` kind is omitted, like
    every other default/absent frame key), and its ``button_label`` when the page sets the text
    of its primary button. The widget renders one step per page, draws each element in its
    place, shows a review page as a terminal readback step, and labels each step's primary
    button with its ``button_label`` (its own generic word when absent).
    """
    frames: list[dict[str, object]] = []
    for page in pages:
        frame: dict[str, object] = {
            "title": page.title,
            "elements": [_page_element_frame(element) for element in page.elements],
        }
        if page.kind != "input":
            frame["kind"] = page.kind
        if page.button_label is not None:
            frame["button_label"] = page.button_label
        frames.append(frame)
    return frames


def _form_reactions_frame(reactions: FormReactions) -> dict[str, object]:
    """A form's reaction triggers as its transcript-frame shape.

    ``{"field_changed", "page_advanced", "submitted", "choices"}`` — the fields whose change
    fires a reaction, the pages whose advance fires one, whether submission is checked by one,
    and the fields whose choice list a reaction may replace. The widget reads these to know
    which on-change/advance/submit events to round-trip to the reaction door.
    """
    return {
        "field_changed": list(reactions.field_changed),
        "page_advanced": list(reactions.page_advanced),
        "submitted": reactions.submitted,
        "choices": list(reactions.choices),
    }


def _location_frame_item(location: LocationElement) -> dict[str, object]:
    """A shared geographic point as its frame shape: the coordinates plus any name and address.

    Each of name and address is omitted when absent. The page renders it as a map-pin element with an
    OpenStreetMap link built from the coordinates — no external tiles, CSP-safe.
    """
    entry: dict[str, object] = {"latitude": location.latitude, "longitude": location.longitude}
    if location.name is not None:
        entry["name"] = location.name
    if location.address is not None:
        entry["address"] = location.address
    return entry


def _wording_frame(wording: Wording | None) -> dict[str, object] | None:
    """A send's ``wording`` catalogue as its transcript-frame shape, or ``None`` when absent.

    The whole catalogue is serialized with its unset members dropped, so the frame carries
    exactly the words the caller set. The widget reads the members its surfaces draw and
    defaults every other; a member for a surface the web does not draw (a message line, an
    answer page) rides the frame inert, exactly as it rides a send for the channels that do.
    """
    if wording is None:
        return None
    return wording.model_dump(mode="json", exclude_none=True)


def _require_recipient(requested: str | None, message: str) -> str:
    """The caller-supplied address, or raise ``ChannelAddressError`` — this channel has no default recipient."""
    if requested is None:
        raise ChannelAddressError(message)
    return requested


def _canonical_identity(value: str, refusal: type[ChannelDeliveryError] = ChannelDeliveryError) -> str:
    """The identity trimmed to the bridge's canonical form, so a transcript key here matches the doors'.

    The same shape the doors enforce: blank, over-long, or carrying the ``:`` that
    separates a composite recipient is refused LOUDLY with ``refusal``. Writing one anyway
    would key a transcript the stream door can never be asked for, so the ask would
    black-hole silently instead of failing.
    """
    identity = value.strip()
    if not identity or len(identity) > _MAX_IDENTITY_CHARS or ":" in identity:
        raise refusal(
            f"web send names {value!r}, which is not a usable web route identity "
            f"(non-blank, ':'-free, at most {_MAX_IDENTITY_CHARS} characters); it qualifies the transcript key"
        )
    return identity


async def _release_shielded(interaction_id: str) -> None:
    """Free a reservation even while the caller is being cancelled.

    ``CancelledError`` is a ``BaseException``, so it slips past ``except Exception``,
    and a plain ``await`` in the unwind is cancelled again before it reaches Redis.
    The release runs as its own shielded task instead — the reservation is freed
    rather than pinning the interaction until its TTL.
    """
    task = asyncio.ensure_future(release_question(interaction_id))
    _pending_releases.add(task)
    task.add_done_callback(_pending_releases.discard)
    await asyncio.shield(task)


def _split_recipient(recipient: str | None) -> tuple[str, str]:
    """Split a sender-identity-less web send's ``"<identity>:<visitor-id>"`` recipient into ``(identity, address)``.

    Refuses loudly on a bad shape. The split takes the LAST colon: a visitor id is minted from the urlsafe
    alphabet and so is guaranteed ``:``-free. Whatever is left of it must be a usable identity, which
    ``_canonical_identity`` then enforces — a composite carrying a second colon is refused, not silently
    split into an unreadable transcript key. Every refusal is a ``ChannelAddressError``: the recipient
    names no web conversation.
    """
    value = _require_recipient(recipient, _NO_RECIPIENT)
    identity, separator, address = value.rpartition(":")
    if not separator or not identity or not address:
        raise ChannelAddressError(f"web recipient must be '<identity>:<visitor-id>', got {value!r}")
    return _canonical_identity(identity, ChannelAddressError), address


class WebChannel:
    """Satisfies the ``tai42_contract.channels.Channel`` protocol.

    Advertises ``supports_form_delivery`` — the chat page renders a schema-driven
    form widget, so a ``form`` question is delivered here. ``notify`` renders the WHOLE
    interactive vocabulary the page owns pixel-for-pixel: media cards (image inline,
    document as a download card, video/audio as native players, link as a safe anchor),
    tappable reply chips and link-action buttons, sectioned reply lists, a media header
    and a muted footer, a shared location as a map-pin element, and ask-less forms —
    ``supports_media_notifications`` / ``supports_interactive_notifications`` /
    ``supports_location_notifications`` / ``supports_form_notifications``. It advertises
    NO template capability (``supports_template_notifications`` absent) — a template is a
    vendor construct with no place on a page this plugin renders itself.
    """

    # The page renders a schema-driven form widget, so the ask helper may route
    # a ``form`` delivery here; absent this flag it never would.
    supports_form_delivery: ClassVar[bool] = True
    # A reacting form is answered in the web chat, and the widget routes each on-change /
    # page-advance / submit event through this plugin's OWN session door (the react sibling
    # of the answer door), which runs the form's reaction with the ticket kept off the
    # browser. The ask helper reads this (on top of
    # ``supports_form_delivery``) before admitting a reacting form here; absent it, a
    # reacting form to this channel is refused loudly at the ask door.
    supports_form_reaction: ClassVar[bool] = True
    # The widget's date and time control answers with the browser's own offset.
    supports_form_date_time: ClassVar[bool] = True
    reply_texts: ClassVar[tuple[ReplyTextDeclaration, ...]] = WEB_REPLY_TEXTS
    # notify carries a media card and a tappable option list (reply chips + link
    # actions, flat or sectioned); the central notify_user / conversations-delivery
    # capability guards read these before dispatching. Templates stay unsupported.
    supports_media_notifications: ClassVar[bool] = True
    supports_interactive_notifications: ClassVar[bool] = True
    # notify carries a shared location: the page renders a map-pin element (readable
    # coordinates/name/address + an OpenStreetMap link, no external tiles). Absent this
    # flag the delivery guard would refuse a location part to this channel.
    supports_location_notifications: ClassVar[bool] = True
    # notify also carries an ask-less form (a schema notification): the page renders
    # the same schema-driven widget as a fillable card, and the submission enters the
    # conversation as a participant message through this plugin's own form door.
    supports_form_notifications: ClassVar[bool] = True
    # react_to_message puts an emoji on the visitor's own message; the page draws it there.
    supports_message_reactions: ClassVar[bool] = True
    # The chat page is served by this deployment and fetches a served media reference from it,
    # so a picture the platform holds arrives here as that reference.
    fetches_media_from_this_deployment: ClassVar[bool] = True
    # A working-on-it frame lives this long on the page unless a later frame
    # replaces it; the caller re-asserts within that lifetime while work runs.
    working_signal_expiry_seconds: ClassVar[float] = 10.0
    # The web chat page has no medium length cap; a large split bound keeps an agent answer whole
    # while the delivery machine's chunk cap still bounds a runaway fan-out (operator-overridable).
    max_message_chars: ClassVar[int] = 8000
    # The address a conversation route on this channel names as its ``our_identity``.
    identity_hint: ClassVar[str] = (
        "Any name you choose, without ':'; visitors chat at /api/channels/web/chat/<that name>."
    )

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        """The web route identity and the visitor id a send goes to, from either addressing.

        With ``sender_identity`` set (a conversation's send) it IS the web route identity and
        ``recipient`` is the bare visitor id. Without it (an ask or ``notify_user`` send outside
        any conversation) the identity rides in ``recipient`` as the composite
        ``"<identity>:<visitor-id>"``. Both require a recipient: this channel has no default. A
        missing or malformed recipient is a ``ChannelAddressError``; an unusable bridge identity
        is a ``ChannelDeliveryError``. The pair is the one the message door passes to ``accept``
        for the same visitor, so it is also the address every completed send reports.
        """
        if sender_identity is None:
            identity, address = _split_recipient(recipient)
        else:
            identity = _canonical_identity(sender_identity)
            address = _require_recipient(recipient, _NO_RECIPIENT)
        return ChannelAddress(our_identity=identity, address=address)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        """Reserve the pending-question record, then append the question to the recipient's chat transcript.

        The deadline is checked BEFORE any reservation or write: a question already
        past its budget is refused loudly for every format. The record is reserved
        BEFORE the transcript append so the answer door can never race a question the
        store does not yet know; a failed OR CANCELLED append releases the
        reservation and re-raises. The record of an ``external`` question names no
        callback URL: it is completed at the page its widget opens, never through
        this plugin's doors, and its record is claimed by its settle alone.
        Every format is appended as-is — the transcript entry carries the format and
        options, and the chat page renders the widget;
        the ``form`` question also carries its answer schema, and only the
        ``external`` widget carries the ``callback_url`` page it must open. Any display
        ``media`` rides the same frame in order and renders through the same
        media-card component the notify path uses — display-only, never answered. The record
        keeps the question's ``sensitive`` flag, so its answer's frame carries no answer.

        Returns the outcome: the transcript pair and the question entry's id.
        """
        target = await self.resolve_address(delivery.recipient, delivery.sender_identity)
        identity, address = target.our_identity, target.address
        external = delivery.answer_format == _EXTERNAL_FORMAT
        record = QuestionRecord(
            callback_url=None if external else delivery.callback_url,
            identity=identity,
            address=address,
            timeout_at=delivery.timeout_at,
            sensitive=delivery.sensitive,
        )
        await reserve_question(delivery.interaction_id, record)
        appended = False
        try:
            async with transcript_order(identity, address):
                entry_id = await append_question(
                    identity,
                    address,
                    delivery.interaction_id,
                    delivery.question,
                    delivery.answer_format,
                    delivery.options,
                    delivery.timeout_at,
                    callback_url=(delivery.callback_url if external else None),
                    schema=delivery.schema,
                    # A form question's per-send values/options and step layout ride the same
                    # frame; the widget prefills, renders the per-send choices, and steps the
                    # pages. Present only for ``form`` (the contract couples them to it).
                    form_data=(_form_data_frame(delivery.data) if delivery.data is not None else None),
                    pages=(_form_pages_frame(delivery.pages) if delivery.pages is not None else None),
                    # A reacting form's triggers ride the same frame so the widget knows which
                    # on-change/advance/submit events to round-trip to the reaction door;
                    # present only when the ask declared reactions (a static form carries none).
                    reactions=(_form_reactions_frame(delivery.reactions) if delivery.reactions is not None else None),
                    # Display media rides the question frame in order, in the same
                    # shape the media-card renders — an ``image`` inline, a ``link``
                    # as a safe anchor; display-only, never part of the answer.
                    media=(
                        [_media_frame_item(item) for item in delivery.media] if delivery.media is not None else None
                    ),
                    # The send's platform-drawn texts ride the question frame so the widget
                    # draws the caller's answer controls, field placeholders, badges,
                    # countdown; absent, the widget shows its own words.
                    wording=_wording_frame(delivery.wording),
                )
                # Set INSIDE the gate: leaving the ``async with`` is a suspension
                # point, and a cancellation delivered there would release the
                # reservation for a question already in the transcript — the visitor
                # would see the ask and their answer would 404.
                appended = True
            return SendOutcome(our_identity=identity, address=address, message_ids=[entry_id])
        finally:
            if not appended:
                # The append failed or was cancelled — free the reservation instead
                # of holding it until its TTL, so the interaction times out cleanly.
                # A release that itself fails is logged, never raised: it would
                # replace the error that brought us here with a second one.
                try:
                    await _release_shielded(delivery.interaction_id)
                except Exception:
                    logger.exception(
                        "could not release the reservation for the pending question %s after a failed append; "
                        "it will expire on its own TTL",
                        delivery.interaction_id,
                    )

    async def settle(self, settlement: ChannelSettlement) -> None:
        """Settle a delivered question that ended elsewhere: claim its record and append one ``chat.settled`` frame.

        The end is left first, to the question's deadline, for an answer at this plugin's own door
        still in flight: the restore after a lost claim settles the card with it. Nothing held —
        answered at that door, being claimed there, or settled already — appends nothing here. The frame lands
        on the transcript pair ``deliver`` stored in the record, together with the claim. A store
        fault raises a retryable :class:`ChannelDeliveryError` and leaves the record for the retry.
        """
        try:
            record = await settle_question(settlement.interaction_id, settlement.end, settlement.timeout_at)
        except RedisError as exc:
            raise ChannelDeliveryError(
                f"could not settle the question {settlement.interaction_id}: {exc}", retryable=True
            ) from exc
        if record is None:
            return
        logger.info("settled question %s: %s", settlement.interaction_id, settlement.end)

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        """Append one agent entry to the recipient's transcript and return the send's outcome.

        The transcript pair comes from whichever addressing the caller used, resolved by
        ``resolve_address``: with ``sender_identity`` set (a send into a web conversation) it IS
        the web route identity and ``recipient`` is the bare visitor id; without it (a send outside
        any conversation) the identity rides in ``recipient`` as the composite
        ``"<identity>:<visitor-id>"``. The outcome carries that pair and the one minted entry id.

        A plain text-only notification lands as a ``chat.message`` entry. A notification
        carrying ANY card content — ``media``, ``options``, ``sections``, ``header``,
        ``footer`` or ``location`` — lands as ONE ``chat.media`` card entry: the message is
        its text; every media item rides the frame's media list in order (an ``image``
        inline, a ``document`` as a download card, ``video``/``audio`` as native players, a
        ``link`` as a safe anchor); flat ``options`` (reply chips + link-action buttons) OR a
        sectioned reply list ride the card's choice surface; a ``header`` display item sits
        above the body and a ``footer`` as a muted trailing line; and a ``location`` renders
        as a map-pin element. A CONTENT-ONLY notification (blank message carried by media or a
        location) lands as the same card with an empty ``text`` — no text bubble. A picture this
        deployment serves reaches the page as its served reference and is drawn under the root
        the page was served at. A template notification is refused loudly — this channel sends
        no vendor templates.

        A ``schema`` notification (an ask-less form) lands as ONE ``chat.form`` card:
        the message is the form's prompt, the schema is the fillable widget, any media
        and any location ride the same card, and the frame carries a server-minted
        submission token. A form part's per-send ``data`` (prefilled values + per-send
        option lists) and ``pages`` (step layout) ride the same card, so the widget opens
        already filled in. The token's record (the transcript pair, the schema, the
        message) is stored for the chat's transcript TTL, so the card is submittable exactly
        as long as it can replay; the submission door reads it, renders the ``label: value``
        text from the STORED schema, and bridges the values as a participant message.
        """
        if notification.template is not None:
            raise NotImplementedError("web channel sends no vendor templates; template notifications are not supported")
        target = await self.resolve_address(notification.recipient, notification.sender_identity)
        identity, address = target.our_identity, target.address

        frame_media = (
            [_media_frame_item(item) for item in notification.media] if notification.media is not None else None
        )
        frame_location = _location_frame_item(notification.location) if notification.location is not None else None

        if notification.schema is not None:
            # An ask-less form: ONE chat.form card carrying the prompt, the schema and
            # a server-minted submission token; media and/or a location may ride the
            # same card (options/sections are impossible beside a schema by contract).
            # The token record is written BEFORE the frame — the reserve-before-append
            # rule — so the moment the card is replayable the submission door already
            # resolves its token. A record whose frame then failed to land is unreadable
            # (the token never left the server) and ages out on its own TTL.
            token = await store_form_record(
                FormRecord(
                    identity=identity,
                    address=address,
                    schema=notification.schema,
                    message=notification.message,
                    # The caller-set opaque per-send tag is kept server-side on the record so it
                    # round-trips to the bridge on submit; it NEVER enters the chat.form frame
                    # below, so the browser never sees or supplies it.
                    form_tag=notification.form_tag,
                    time_zone=notification.time_zone,
                )
            )
            async with transcript_order(identity, address):
                entry_id = await append_form(
                    identity,
                    address,
                    notification.message,
                    notification.schema,
                    token,
                    frame_media,
                    frame_location,
                    # The form's per-send prefill/options and step layout ride the same
                    # frame, so an ask-less form opens already filled in (present only for
                    # a form send, which the contract couples them to).
                    form_data=(_form_data_frame(notification.data) if notification.data is not None else None),
                    pages=(_form_pages_frame(notification.pages) if notification.pages is not None else None),
                    # The ask-less form's platform-drawn texts ride the card frame so the
                    # widget draws the caller's terminal button, field placeholders and
                    # status copy; absent, the widget shows its own words.
                    wording=_wording_frame(notification.wording),
                )
            return SendOutcome(our_identity=identity, address=address, message_ids=[entry_id])

        # A plain text send carries no card content at all; anything else is a card.
        if (
            notification.media is None
            and notification.options is None
            and notification.sections is None
            and notification.location is None
        ):
            async with transcript_order(identity, address):
                entry_id = await append_message(identity, address, "out", notification.message)
            return SendOutcome(our_identity=identity, address=address, message_ids=[entry_id])

        frame_options = (
            [_option_frame_item(option) for option in notification.options]
            if notification.options is not None
            else None
        )
        frame_sections = (
            [_section_frame_item(section) for section in notification.sections]
            if notification.sections is not None
            else None
        )
        # A header is display media (never a link); footer a short trailing line. Both
        # ride an interactive card (the contract requires options/sections present), so
        # they only ever accompany a choice surface.
        frame_header = _media_frame_item(notification.header) if notification.header is not None else None
        async with transcript_order(identity, address):
            entry_id = await append_media(
                identity,
                address,
                notification.message,
                frame_media,
                frame_options,
                frame_sections,
                frame_header,
                notification.footer,
                frame_location,
                # The card's platform-drawn texts ride the frame so the widget draws the
                # caller's accessible name for the flat reply-option group; absent, the
                # widget shows its own word.
                _wording_frame(notification.wording),
            )
        return SendOutcome(our_identity=identity, address=address, message_ids=[entry_id])

    async def react_to_message(self, reaction: MessageReaction) -> None:
        """Put an emoji on the visitor's message: append one ``chat.message_reaction`` frame to the pair's transcript.

        The pair resolves exactly as ``notify`` resolves it. A store fault raises a retryable
        :class:`ChannelDeliveryError`.
        """
        target = await self.resolve_address(reaction.recipient, reaction.sender_identity)
        identity, address = target.our_identity, target.address
        try:
            async with transcript_order(identity, address):
                await append_message_reaction(
                    identity, address, reaction.medium_message_id, "out", reaction.emoji, removed=False
                )
        except RedisError as exc:
            raise ChannelDeliveryError(
                f"could not put the reaction on the message {reaction.medium_message_id}: {exc}", retryable=True
            ) from exc

    async def signal_working(
        self,
        *,
        recipient: str,
        sender_identity: str | None = None,
        medium_message_id: str | None = None,
        active: bool = True,
    ) -> None:
        """Write one ``chat.working`` frame (start on ``active=True``, stop on ``False``) to the pair's page.

        The pair resolves exactly as ``notify`` resolves it. The frame goes to the pair's live
        working stream, never the transcript; it carries this channel's frame lifetime, after
        which the page drops a frame no later one replaced. ``medium_message_id`` is unused:
        the page's indicator belongs to the conversation, not to one inbound message.
        """
        target = await self.resolve_address(recipient, sender_identity)
        await append_working(
            target.our_identity, target.address, active=active, ttl_seconds=self.working_signal_expiry_seconds
        )
