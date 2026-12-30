"""Shared tappable-choice primitives and Meta interactive-message wire caps.

A question and an interactive notification both render options as native
reply buttons, an interactive list, or a numbered-text fallback; this module holds
the shape decision, the wire caps deciding it, and the send of a question's choices.
"""

from __future__ import annotations

from tai42_contract.channels import ChannelDelivery, ChannelInputError, ChannelNotification
from tai42_contract.interactions.models import ChoiceWording

from tai42_channel_whatsapp.channel.send_order import send_pieces
from tai42_channel_whatsapp.client import (
    SentMessage,
    send_interactive_buttons,
    send_interactive_list,
)
from tai42_channel_whatsapp.connection import SendingNumber

# WhatsApp interactive-message caps (Meta Cloud API). A question's options (and an
# interactive notification's) render as reply buttons when they fit the button
# caps, else as a list when every list field fits the list caps, else as numbered
# text. A field longer than its tier's wire cap forces the fallback for the WHOLE
# message — a truncated title/description would show the human content that differs
# from what the author wrote (and Meta 400s an over-cap value outright). The contract
# admits far longer strings than these wire caps (an option/section-title/footer up to
# NOTIFICATION_*_MAX_CHARS, a body up to NOTIFICATION_MESSAGE_MAX_CHARS), so a
# contract-valid notification can still exceed a wire cap; each degrade below keeps the
# whole message renderable rather than shipping a value Meta would reject.
_BUTTON_MAX_COUNT = 3  # reply-buttons: at most three buttons
_BUTTON_TITLE_MAX_CHARS = 20  # reply-button title (also must be unique)
LIST_MAX_ROWS = 10  # list: at most ten rows across all sections
LIST_ROW_TITLE_MAX_CHARS = 24  # list-row title
LIST_ROW_DESCRIPTION_MAX_CHARS = 72  # list-row secondary description line
SECTION_TITLE_MAX_CHARS = 24  # sectioned-list section header
FOOTER_MAX_CHARS = 60  # interactive footer line
CTA_URL_LABEL_MAX_CHARS = 20  # cta_url button display_text (label)
INTERACTIVE_BODY_MAX_CHARS = 1024  # interactive body text
# The DEFAULT list-opening button label; the caller's own ``choice_label`` overrides it per send.
LIST_BUTTON_LABEL = "Choose an option"
# Meta's cap on the list-opening button (``action.button``): up to 20 characters.
_LIST_BUTTON_MAX_CHARS = 20
# The footer on the numbered-text fallback — the human types an option instead of tapping.
NUMBERED_FALLBACK_FOOTER = "Reply with the text of one option."


def choice_of(send: ChannelDelivery | ChannelNotification) -> ChoiceWording | None:
    """The send's ``wording.choice`` chapter, or ``None`` when the send carried no choice wording."""
    return send.wording.choice if send.wording is not None else None


def guard_choice_label(label: str | None) -> None:
    """Refuse a caller ``choice_label`` over Meta's list-button cap, before any store or send.

    The label rides the list-opening button where the choice draws as a list; the cap is the
    medium's for that control, so the same label must not pass on three options (buttons) and fail
    on four (a list). A label over the cap is a permanent input refusal (:class:`ChannelInputError`),
    run regardless of the shape the message ends up rendering as — never truncated, never retried.
    """
    if label is not None and len(label) > _LIST_BUTTON_MAX_CHARS:
        raise ChannelInputError(
            f"choice-list button label is {len(label)} characters; WhatsApp caps the list button at "
            f"{_LIST_BUTTON_MAX_CHARS} characters"
        )


def numbered_body(body: str, options: list[str], reply_hint: str | None = None) -> str:
    """The numbered-text fallback body for a tappable choice past the interactive caps.

    The body, the options numbered 1-based, then the type-an-option hint — the caller's
    ``reply_hint`` when set, else the generic :data:`NUMBERED_FALLBACK_FOOTER`.
    """
    lines = [body]
    lines.extend(f"{index}. {option}" for index, option in enumerate(options, start=1))
    lines.append(reply_hint or NUMBERED_FALLBACK_FOOTER)
    return "\n".join(lines)


def interactive_choice_kind(
    body: str,
    options: list[str],
    *,
    allow_buttons: bool = True,
    descriptions: list[str | None] | None = None,
) -> str:
    """Which native shape a tappable-choice message renders as: ``"buttons"``, ``"list"``, or ``"fallback"``.

    ``"fallback"`` is numbered text, used when it fits neither interactive shape. Shared by
    the question and the interactive notification.

    ``allow_buttons=False`` skips the reply-buttons shape (buttons render no per-row
    description, so a notification whose reply options carry descriptions prefers the list
    even when it would otherwise fit buttons).

    ``descriptions`` (aligned with ``options`` when given) carries each row's optional
    secondary line. A description longer than ``LIST_ROW_DESCRIPTION_MAX_CHARS`` cannot
    ride the list either — and a described option can never be a button (its caller sets
    ``allow_buttons=False``), so the WHOLE message degrades a tier to numbered text rather
    than silently dropping authored content or shipping an over-cap value Meta 400s.
    """
    if len(body) > INTERACTIVE_BODY_MAX_CHARS:
        return "fallback"
    if (
        allow_buttons
        and len(options) <= _BUTTON_MAX_COUNT
        and all(len(option) <= _BUTTON_TITLE_MAX_CHARS for option in options)
        # Reply-button titles must be unique; duplicate option text falls to a list.
        and len(set(options)) == len(options)
    ):
        return "buttons"
    if (
        len(options) <= LIST_MAX_ROWS
        and all(len(option) <= LIST_ROW_TITLE_MAX_CHARS for option in options)
        and (
            descriptions is None
            or all(
                description is None or len(description) <= LIST_ROW_DESCRIPTION_MAX_CHARS
                for description in descriptions
            )
        )
    ):
        return "list"
    return "fallback"


async def send_choice(
    number: SendingNumber,
    target: str,
    body: str,
    options: list[str],
    ids: list[tuple[str, str]],
    choice: ChoiceWording | None = None,
) -> list[SentMessage]:
    """Send a question with tappable choices in its native shape; return its messages in send order.

    ``ids`` are the ``(id, title)`` reply ids; the numbered fallback carries no ids (the
    human types an option). ``choice`` is the caller's choice wording: its ``label`` draws the
    list-opening button (list shape only; the buttons and numbered-text shapes draw no opener),
    else the generic :data:`LIST_BUTTON_LABEL`, and its ``reply_hint`` draws the type-an-option
    line on the numbered-text shape, else :data:`NUMBERED_FALLBACK_FOOTER`. The
    buttons and the list are one message; numbered text too long for one goes out in pieces.
    """
    choice_label = choice.label if choice is not None else None
    reply_hint = choice.reply_hint if choice is not None else None
    kind = interactive_choice_kind(body, options)
    if kind == "buttons":
        return [await send_interactive_buttons(number, target, body=body, buttons=ids)]
    if kind == "list":
        sections = [{"rows": [{"id": rid, "title": title} for rid, title in ids]}]
        return [
            await send_interactive_list(
                number,
                target,
                body=body,
                button_text=choice_label or LIST_BUTTON_LABEL,
                sections=sections,
            )
        ]
    return await send_pieces(number, target, numbered_body(body, options, reply_hint))
