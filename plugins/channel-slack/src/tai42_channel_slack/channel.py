"""The Slack ``Channel`` — ``deliver`` (questions), ``notify`` and ``react_to_message``.

The first two post by ``chat.postMessage``, the third puts an emoji on a participant's message by
``reactions.add``. Content Slack cannot take raises :class:`~tai42_contract.channels.ChannelInputError`
and ANY other failure :class:`~tai42_contract.channels.ChannelDeliveryError`, never a silent drop.
Slack reports most failures as HTTP 200 with ``{"ok": false, "error": …}``, so success is decided by
the JSON ``ok`` field, not the HTTP status. ``notify`` shares recipient resolution and send validation
with ``deliver`` but posts a plain message (no correlation, no deadline, no reply) and returns the
posted ``ts``. Everything goes out as the bot of the workspace ``sender_identity`` names, a send that
names none as the default connection's.

The recipient allowlist governs ask deliveries; a bridge reply goes solely to
the conversation that initiated it, resolved by the bridge, not the allowlist.

Tier-1 (``confirm``/``external``) skip correlation: their answers travel through
the callback door directly (delivered with the callback URL as a plain link),
never a typed chat reply. Only ``text`` and ``select`` take the Tier-2
typed-reply path.

``form`` questions (``supports_form_delivery``) take a third path: the message
carries a button that opens a Block Kit modal, and the answer arrives as a
``view_submission`` on the interactivity door — the form record reserved here (in
Redis, before the send) holds what that door needs.

A message is drawn from its blocks, their sections its whole composed text: each author's text is escaped as it
enters the composition, and the channel's own codes are written into the escaped text.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, ClassVar

from redis.exceptions import RedisError
from tai42_contract.channels import (
    ChannelAddress,
    ChannelAddressError,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelInputError,
    ChannelNotification,
    ChannelSettlement,
    Correlation,
    MessageReaction,
    SendOutcome,
)
from tai42_contract.interactions import CALLBACK_LINK_FORMATS
from tai42_kit.settings import NotConfiguredError, require

from tai42_channel_slack.blocks import (
    authored_mrkdwn,
    build_flat_option_blocks,
    build_footer_block,
    build_header_blocks,
    build_location_block,
    build_media_blocks,
    build_option_blocks,
    build_section_blocks,
    escape_mrkdwn,
    flat_options_text_lines,
    location_text_line,
    options_fit_buttons,
    sections_text_lines,
    text_section,
)
from tai42_channel_slack.client import PostedMessage, add_reaction, post_message
from tai42_channel_slack.connection import CONNECTOR_ID, SlackBot, bot_for_send
from tai42_channel_slack.correlation import (
    QuestionRecord,
    release_question,
    reserve_question,
    store_correlation,
    thread_key,
)
from tai42_channel_slack.form_blocks import FormSchemaError, slack_instant
from tai42_channel_slack.form_views import review_page, review_view
from tai42_channel_slack.forms import build_message_blocks, fields_view, start_view, validate_form_schema
from tai42_channel_slack.settings import SlackSettings, slack_settings

# The default message lines, each the platform's word a caller's ``wording.lines`` member
# overrides. ``{url}``/``{deadline}``/``{options}`` are filled by a plain substitution, after the line is
# escaped, with the channel's own value (the callback URL's link, the deadline's date token, the joined
# option list); the caller sets the sentence, the channel the value.
_ANSWER_LINK_LINE = "Answer here: {url}"
_DEADLINE_LINE = "Deadline: {deadline}"
_REPLY_LINE = "Reply in this thread."
_OPTIONS_LINE = "Options: {options}"


def _render_text(delivery: ChannelDelivery) -> str:
    """The question's whole message as composed mrkdwn: what its sections draw, and the notification's text.

    After the question: a ``confirm``/``external`` one carries the callback URL as a link and the deadline; a
    ``text``/``select`` one its options where they fit no button, then the reply-in-thread line (the thread is the
    correlation key) and the deadline; a ``form`` one, answered in its modal, the deadline alone.

    Each line is the caller's ``wording.lines`` member when set, the platform's word otherwise.
    """
    words = delivery.wording.lines if delivery.wording is not None else None

    def line(word: str | None, default: str) -> str:
        return authored_mrkdwn(word or default)

    deadline = line(words and words.deadline, _DEADLINE_LINE).replace(
        "{deadline}", slack_instant(delivery.timeout_at, delivery.time_zone)
    )
    lines = [authored_mrkdwn(delivery.question)]
    if delivery.answer_format == "form":
        return "\n".join([*lines, deadline])
    if delivery.answer_format in CALLBACK_LINK_FORMATS:
        url = f"<{escape_mrkdwn(delivery.callback_url)}>"
        lines.append(line(words and words.answer_link, _ANSWER_LINK_LINE).replace("{url}", url))
        return "\n".join([*lines, deadline])
    if delivery.options and not options_fit_buttons(delivery.options):
        options = ", ".join(authored_mrkdwn(option) for option in delivery.options)
        lines.append(line(words and words.options, _OPTIONS_LINE).replace("{options}", options))
    lines.append(f"{line(words and words.reply, _REPLY_LINE)} {deadline}")
    return "\n".join(lines)


def _notification_blocks(notification: ChannelNotification) -> list[dict[str, Any]]:
    """The Block Kit blocks of a ``notify`` send.

    Order: an optional header display item, then the message's sections (none when the message is
    blank — a content-only send), then display media, a shared location, the interactive choice
    surface (flat options OR a sectioned list), and finally the footer.
    An image Slack cannot load (header or media; a ``data:`` url, a relative served-media
    reference) raises :class:`ChannelInputError` here, before any send. A
    :class:`ChannelTemplate` and a form ``schema`` are not renderable on this channel (see the
    capability notes on :class:`SlackChannel`) and are refused loudly rather than silently
    dropped, defending the channel even if a caller reaches it past the guards.
    """
    if notification.template is not None:
        raise ChannelInputError(
            "slack cannot render a vendor template: it has no approved-template registry, so the "
            "template's substitution parameters have no message skeleton to render into"
        )
    if notification.schema is not None:
        raise ChannelInputError(
            "slack does not render ask-less form notifications; it has no notify-form submission surface"
        )
    location, footer = notification.location, notification.footer
    return [
        *build_header_blocks(notification.header),
        *text_section(authored_mrkdwn(notification.message)),
        *build_media_blocks(notification.media),
        *([build_location_block(location)] if location is not None else []),
        *build_flat_option_blocks(notification.options),
        *build_section_blocks(notification.sections),
        *([build_footer_block(footer)] if footer is not None else []),
    ]


def _notification_text_fallback(notification: ChannelNotification) -> str:
    """The ``text`` a notification's preview shows: the message as its sections draw it.

    The interactive/location content follows as lines, so the preview names what the blocks draw
    beside the message; visual-only content (media, header, footer) rides the blocks alone, and a
    send of nothing else has a blank ``text``.
    """
    parts = [authored_mrkdwn(notification.message)] if notification.message.strip() else []
    if notification.options:
        parts.append(flat_options_text_lines(notification.options))
    if notification.sections:
        parts.append(sections_text_lines(notification.sections))
    if notification.location is not None:
        parts.append(location_text_line(notification.location))
    return "\n".join(parts)


def _resolve_recipient(settings: SlackSettings, requested: str | None) -> str:
    """The conversation id to send to.

    A caller-requested recipient must be on the operator allowlist or is refused
    loudly (fail CLOSED; empty allowlist rejects every request); no requested
    recipient uses the operator-set default (no allowlist check). Either refusal is a
    :class:`ChannelAddressError`.
    """
    if requested is None:
        return _default_recipient(settings)
    if requested not in set(settings.allowed_recipients):
        raise ChannelAddressError(
            f"recipient {requested!r} is not on CHANNEL_SLACK_ALLOWED_RECIPIENTS; refusing to send"
        )
    return requested


def _default_recipient(settings: SlackSettings) -> str:
    """``CHANNEL_SLACK_DEFAULT_RECIPIENT``, or :class:`ChannelAddressError` naming it when unset."""
    try:
        return require(settings.default_recipient, "the slack channel", "CHANNEL_SLACK_DEFAULT_RECIPIENT")
    except NotConfiguredError as exc:
        raise ChannelAddressError(str(exc)) from exc


def _sent_outcome(bot: SlackBot, posted: PostedMessage) -> SendOutcome:
    """The outcome of one accepted ``chat.postMessage``: the workspace, the conversation id, the ``ts``.

    The address is the conversation the response names, the id the events door passes as
    ``client_address`` (a send to a user id lands in a direct-message conversation whose id only
    the response gives).
    """
    return SendOutcome(our_identity=bot.workspace_id, address=posted.channel, message_ids=[posted.ts])


def _form_options_dict(delivery: ChannelDelivery) -> dict[str, list[dict[str, Any]]]:
    """The form's per-send options as plain JSON, by field; empty when the ask carried none."""
    if delivery.data is None:
        return {}
    return {
        name: [choice.model_dump(exclude_none=True) for choice in choices]
        for name, choices in delivery.data.options.items()
    }


def _form_pages_list(delivery: ChannelDelivery) -> list[dict[str, Any]] | None:
    """The form's step layout as plain JSON, or ``None`` when the ask carried one page.

    Each page is ``{"title", "elements", "kind", "button_label"?}`` — the ordered elements (each
    field and each display block, heading/body/image, static or slotted), the input/review kind
    and the page's primary-button label, so the modal draws every element in its place, a review
    step, and the form's terminal ``submit`` from the LAST page's label.
    """
    if delivery.pages is None:
        return None
    pages: list[dict[str, Any]] = []
    for page in delivery.pages:
        entry: dict[str, Any] = {
            "title": page.title,
            "elements": [element.model_dump(exclude_none=True) for element in page.elements],
            "kind": page.kind,
        }
        if page.button_label is not None:
            entry["button_label"] = page.button_label
        pages.append(entry)
    return pages


def _form_reactions_dict(delivery: ChannelDelivery) -> dict[str, Any] | None:
    """The form's reaction triggers as plain JSON, or ``None`` when the form does not react.

    A reactions block with no trigger (no field change, page advance, or submit) is a static
    form, so it yields ``None`` — the modal carries no reactive controls.
    """
    reactions = delivery.reactions
    if reactions is None or not reactions.has_trigger():
        return None
    return {
        "field_changed": list(reactions.field_changed),
        "page_advanced": list(reactions.page_advanced),
        "submitted": reactions.submitted,
        "choices": list(reactions.choices),
    }


def _form_question(delivery: ChannelDelivery, schema: dict[str, Any]) -> QuestionRecord:
    """The record of the form as asked, before its message is posted."""
    return QuestionRecord(
        interaction_id=delivery.interaction_id,
        question=delivery.question,
        schema=schema,
        pages=_form_pages_list(delivery),
        reactions=_form_reactions_dict(delivery),
        wording=delivery.wording.model_dump(mode="json", exclude_none=True) if delivery.wording is not None else None,
        values=dict(delivery.data.values) if delivery.data is not None else {},
        options=_form_options_dict(delivery),
        display={},
        time_zone=delivery.time_zone,
        timeout_at=delivery.timeout_at,
    )


async def _deliver_form(bot: SlackBot, target: str, delivery: ChannelDelivery) -> PostedMessage:
    """Deliver a ``form`` question: post its text and an open-modal button after reserving the form's state.

    The message and the views of the form as it opens are composed BEFORE any store or send, so a
    part Slack cannot draw is a permanent refusal here (:class:`FormSchemaError`, a
    ``ChannelInputError``), never a form that fails at the click. The record is reserved before the
    send, so a quick tap finds it, and released if the send fails, so no live record stands with no
    message behind it.
    """
    if not delivery.schema:
        # The contract guarantees a non-empty schema for a form; a gap here is a
        # delivery failure, not a silent plain-text send.
        raise ChannelDeliveryError("form answer_format requires a non-empty schema")
    question = _form_question(delivery, delivery.schema)
    opening = start_view(
        question, view_id="", workspace_id=bot.workspace_id, conversation=target, time_zone=question.time_zone
    )
    fields_view(question, opening)
    if review_page(question) is not None:
        review_view(question, opening)
    words = delivery.wording
    text = _render_text(delivery)
    blocks = [
        *build_media_blocks(delivery.media),
        *build_message_blocks(
            text,
            delivery.interaction_id,
            words.form.open if words is not None and words.form is not None else None,
        ),
    ]
    await reserve_question(
        question,
        Correlation(
            callback_url=delivery.callback_url,
            interaction_id=delivery.interaction_id,
            ttl_deadline=delivery.timeout_at,
            on_mismatch=delivery.on_mismatch,
            wording=delivery.wording,
        ),
    )
    try:
        return await post_message(bot, target, text, blocks)
    except Exception:
        await release_question(delivery.interaction_id)
        raise


class SlackChannel:
    """Registered under ``"slack"``; satisfies ``tai42_contract.channels.Channel``."""

    # Advertised richer-send capabilities the central notify/answer-delivery guards read
    # before handing a rich notification over:
    #   * media — Block Kit image blocks (image) and labelled link lines (link and, absent
    #     a files.upload seam, document/video/audio);
    #   * interactive — Block Kit option buttons (typed reply/link options) and titled
    #     sectioned option lists;
    #   * location — a section naming the place with an OpenStreetMap link.
    # NOT advertised (honest capability decline, so the platform refuses the send loudly
    # rather than dropping content or sending a meaningless payload):
    #   * template — a :class:`ChannelTemplate` is a pre-approved VENDOR template referenced
    #     by name+language whose body/button text lives in the provider's approved registry;
    #     Slack has no such registry (and no out-of-window restriction), so the model carries
    #     only substitution parameters with no template skeleton to render them into. Slack
    #     cannot reconstruct the message, so it declines the capability;
    #   * form notifications — this channel delivers ask-bound forms (supports_form_delivery)
    #     but has no ask-less notify-form submission surface.
    supports_media_notifications: ClassVar[bool] = True
    supports_interactive_notifications: ClassVar[bool] = True
    supports_location_notifications: ClassVar[bool] = True
    supports_form_delivery: ClassVar[bool] = True
    # Slack's date and time picker reports the instant.
    supports_form_date_time: ClassVar[bool] = True
    # A reacting form routes its triggers back through the interactivity door: a
    # ``dispatch_action`` field change reaches the reaction chokepoint and the modal is
    # re-rendered via ``views.update``; the submitted check runs on ``view_submission``. So
    # this channel accepts a reacting form (one whose ask names a ``reaction_tool``), never
    # refused at the ask door nor silently rendered inert.
    supports_form_reaction: ClassVar[bool] = True
    supports_message_reactions: ClassVar[bool] = True
    # The Slack Web API exposes no bot typing indicator (only the RTM/Socket
    # user_typing frame, unsupported by this plugin), so this channel emits no
    # working-on-it signal.
    working_signal_expiry_seconds: ClassVar[None] = None
    # Slack accepts a large message body; the conversation-delivery machine splits a long answer
    # against this generous cap (an operator may override it per deployment).
    max_message_chars: ClassVar[int] = 40000
    # The connector whose connections are the accounts this channel sends as.
    connector_id: ClassVar[str] = CONNECTOR_ID

    def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
        """Enforce this channel's ask-time-knowable Block Kit caps at ask-time, before any state is written.

        Covers the supported property subset, the label cap, the static-select option-count and
        per-option text caps, and the modal 100-block cap. A violation is refused here as a
        ``ValueError`` so a schema the delivery path could never render is rejected up front instead
        of persisting a question that only fails at delivery; ``forms`` is the single mapping
        definition, its delivery-time ``FormSchemaError`` becoming the ask-time ``ValueError``.
        """
        try:
            validate_form_schema(schema, question, option_fields)
        except FormSchemaError as exc:
            raise ValueError(str(exc)) from exc

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        """The workspace and the conversation a send with these values posts as and into.

        The identity is the workspace of ``sender_identity``'s connection, or of the default
        connection where none is given (:func:`bot_for_send`). With a ``sender_identity`` (a
        bridge reply) the recipient is taken as given, the allowlist bypassed, else
        ``CHANNEL_SLACK_DEFAULT_RECIPIENT``. Without it the recipient follows
        ``_resolve_recipient``'s allowlist policy. The address is the recipient as the caller
        names it, which for a user id is not the direct-message conversation id the send's
        outcome reports. An unresolvable connection or recipient raises :class:`ChannelAddressError`.
        """
        settings = slack_settings()
        identity = (await bot_for_send(sender_identity)).workspace_id
        if sender_identity is None:
            return ChannelAddress(our_identity=identity, address=_resolve_recipient(settings, recipient))
        address = recipient if recipient is not None else _default_recipient(settings)
        return ChannelAddress(our_identity=identity, address=address)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        """Deliver ``delivery`` as a Slack message, storing the reply correlation for a Tier-2 typed reply.

        Returns the outcome of the posted message (``_sent_outcome``).
        """
        # The connection is read at each send, so one written since serves this one.
        pair = await self.resolve_address(delivery.recipient, delivery.sender_identity)
        bot = await bot_for_send(pair.our_identity)
        target = pair.address
        if delivery.answer_format == "form":
            return _sent_outcome(bot, await _deliver_form(bot, target, delivery))
        text = _render_text(delivery)
        blocks = [*text_section(text), *build_media_blocks(delivery.media), *build_option_blocks(delivery.options)]
        posted = await post_message(bot, target, text, blocks)
        if delivery.answer_format in CALLBACK_LINK_FORMATS:
            # Tier-1 (confirm/external): the plain link IS the answer path — no
            # correlation entry, no threaded reply expected.
            return _sent_outcome(bot, posted)
        await store_correlation(
            thread_key(bot.workspace_id, posted.channel, posted.ts),
            delivery.callback_url,
            delivery.interaction_id,
            delivery.timeout_at,
            on_mismatch=delivery.on_mismatch,
        )
        return _sent_outcome(bot, posted)

    async def settle(self, settlement: ChannelSettlement) -> None:
        """Release what this channel kept for a delivered question that ended, whatever its end.

        A form question's record and the views open on it, or a thread question's correlation, each only
        while it is still held for ``settlement.interaction_id``. Idempotent, and a no-op when nothing is
        held. The message sent is left as it is. A store fault raises a retryable :class:`ChannelDeliveryError`.
        """
        try:
            await release_question(settlement.interaction_id)
        except RedisError as exc:
            raise ChannelDeliveryError(
                f"could not release the settled question {settlement.interaction_id}: {exc}", retryable=True
            ) from exc

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        """Post one plain fire-and-forget message via ``chat.postMessage``, returning its outcome.

        No correlation, no deadline, no reply. The workspace and
        the recipient are ``resolve_address``'s for the notification's recipient and
        ``sender_identity``. The outcome carries the posted conversation id and ``ts``
        (``_sent_outcome``). A return means Slack ACCEPTED it (not that a human saw it); any
        failure raises ``ChannelDeliveryError``.
        """
        pair = await self.resolve_address(notification.recipient, notification.sender_identity)
        bot = await bot_for_send(pair.our_identity)
        # A tap on a reply button enters the conversation as a visitor message (the interactivity
        # door bridges it, echoing any author-set option id back as ``params.reply_id``).
        blocks = _notification_blocks(notification)
        text = _notification_text_fallback(notification)
        return _sent_outcome(bot, await post_message(bot, pair.address, text, blocks))

    async def react_to_message(self, reaction: MessageReaction) -> None:
        """Put ``reaction.emoji``, a Slack emoji name, on the participant's message via ``reactions.add``.

        It goes out as the workspace ``sender_identity`` names, into the conversation ``recipient`` names. A return
        means Slack accepted it. A name Slack does not take raises :class:`ChannelInputError`; any other failure
        raises :class:`ChannelDeliveryError`.
        """
        bot = await bot_for_send(reaction.sender_identity)
        await add_reaction(bot, reaction.recipient, reaction.medium_message_id, reaction.emoji)
