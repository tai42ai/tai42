"""The texts a visitor reads in a web chat that no sender wrote: the channel's own replies, and those its page draws."""

from __future__ import annotations

from typing import Any, Final

from tai42_contract.app import tai42_app
from tai42_contract.conversations import PluralForms, ReplyTextDeclaration, ResolvedReplyTexts

from tai42_channel_web.channel_door import CHANNEL_NAME

_ENTRY_REFUSED: Final = "This chat is private. Open it from the link you were given."

_REFUSED_REQUESTS: Final = (
    ReplyTextDeclaration(
        code="session_ended",
        description="The visitor's session is gone; a reload of the page starts a new one.",
        default="Your chat session ended — reload the page to start a new one.",
    ),
    ReplyTextDeclaration(
        code="wrong_site",
        description="A request of the page came from another site.",
        default="This chat only works on the site it belongs to.",
    ),
    ReplyTextDeclaration(
        code="not_listening",
        description="No route answers this chat.",
        default="This chat isn't available — there's no one listening on the other end.",
    ),
    ReplyTextDeclaration(
        code="busy",
        description="The chat takes no more requests at this moment.",
        default="I'm getting a lot of messages right now — give me a minute and send that again.",
    ),
    ReplyTextDeclaration(
        code="not_switched_on",
        description="The installation keeps no chats, so this one cannot run.",
        default="Chat is not switched on for this deployment.",
    ),
    ReplyTextDeclaration(
        code="too_long",
        description="What the visitor sent is over the size the chat takes; {subject} is one of the subject texts.",
        default="{subject} is too long to send — try again with a shorter one.",
        tokens=("subject",),
    ),
    ReplyTextDeclaration(
        code="not_sent",
        description="What the visitor sent was not taken; {subject} is one of the subject texts.",
        default="{subject} couldn't be sent.",
        tokens=("subject",),
    ),
    ReplyTextDeclaration(
        code="failed",
        description="A request of the page failed and nothing says why.",
        default="Something went wrong — that didn't get through. Try again.",
    ),
    ReplyTextDeclaration(
        code="attachment_gone",
        description="An attachment can no longer be sent with its message.",
        default="That attachment is no longer available — attach it again to send it.",
    ),
    ReplyTextDeclaration(
        code="entry_refused",
        description="A new conversation was refused because the chat opens only from an entry link.",
        default=_ENTRY_REFUSED,
    ),
    ReplyTextDeclaration(
        code="subject_message",
        description="What stands for {subject} where a chat message was refused.",
        default="That message",
    ),
    ReplyTextDeclaration(
        code="subject_answer",
        description="What stands for {subject} where an answer to a question was refused.",
        default="That answer",
    ),
    ReplyTextDeclaration(
        code="subject_form",
        description="What stands for {subject} where a form was refused.",
        default="That form",
    ),
    ReplyTextDeclaration(
        code="subject_request",
        description="What stands for {subject} where any other request was refused.",
        default="That request",
    ),
)

_ATTACHMENTS: Final = (
    ReplyTextDeclaration(
        code="upload_too_large",
        description="A file the visitor attached is over the size the chat takes.",
        default="That file is too large.",
    ),
    ReplyTextDeclaration(
        code="upload_type_not_supported",
        description="A file the visitor attached is of a type the chat does not take.",
        default="That file type is not supported.",
    ),
    ReplyTextDeclaration(
        code="upload_store_unavailable",
        description="The chat cannot keep files at this moment.",
        default="Attachments aren't available right now.",
    ),
    ReplyTextDeclaration(
        code="upload_failed",
        description="A file did not upload; the text is the button that tries again.",
        default="Upload failed — tap to retry.",
    ),
    ReplyTextDeclaration(
        code="upload_offline",
        description="A file waits for the connection to come back.",
        default="You're offline — the upload will retry when you reconnect.",
    ),
    ReplyTextDeclaration(
        code="attachments_limit",
        description="The visitor attached more files than one message takes.",
        default=PluralForms(
            {
                "one": "You can attach up to {max} file per message.",
                "other": "You can attach up to {max} files per message.",
            }
        ),
        tokens=("max",),
        plural_token="max",  # noqa: S106 - the name of a text's placeholder, no secret
    ),
)

_CONVERSATION: Final = (
    ReplyTextDeclaration(
        code="message_unavailable",
        description="Stands in the conversation for a message that can no longer be shown.",
        default="This message is unavailable.",
    ),
    ReplyTextDeclaration(
        code="message_too_long",
        description="The message being written has no room left; a screen reader says it.",
        default="You have reached the message length limit",
    ),
    ReplyTextDeclaration(
        code="form_malformed",
        description="A form cannot be drawn or sent as it was made; {detail} says what is wrong with it, in English.",
        default="This form is malformed: {detail}",
        tokens=("detail",),
    ),
    ReplyTextDeclaration(
        code="unreachable",
        description="The conversation could not be loaded; the page goes on trying.",
        default="We can't reach the conversation right now — it will reconnect on its own.",
    ),
    ReplyTextDeclaration(
        code="partly_unavailable",
        description="A part of the conversation could not be read.",
        default="Part of this conversation couldn't be shown.",
    ),
)

# The pages the chat link opens in place of the chat, each a heading and a text.
_REFUSAL_PAGES: Final = (
    ReplyTextDeclaration(
        code="page_not_a_navigation_heading",
        description="The heading of the page shown where the chat link was opened inside another page.",
        default="Open the chat in its own page",
    ),
    ReplyTextDeclaration(
        code="page_not_a_navigation_text",
        description="The text of the page shown where the chat link was opened inside another page.",
        default=(
            "This chat starts a session only when its page is opened directly. "
            "Open the chat link in your browser to start chatting."
        ),
    ),
    ReplyTextDeclaration(
        code="page_link_invalid_heading",
        description="The heading of the page shown for a chat link whose parameters cannot be taken.",
        default="This chat link is not valid",
    ),
    ReplyTextDeclaration(
        code="page_link_invalid_text",
        description="The text of the page shown for a chat link whose parameters cannot be taken.",
        default="This chat link is not valid. Please check the link and try again.",
    ),
    ReplyTextDeclaration(
        code="page_entry_refused_heading",
        description="The heading of the page shown where the chat opens only from an entry link.",
        default="This chat is private",
    ),
    ReplyTextDeclaration(
        code="page_entry_refused_text",
        description="The text of the page shown where the chat opens only from an entry link.",
        default=_ENTRY_REFUSED,
    ),
    ReplyTextDeclaration(
        code="page_unavailable_heading",
        description="The heading of the page shown where the chat page itself cannot be served.",
        default="Chat is unavailable",
    ),
    ReplyTextDeclaration(
        code="page_unavailable_text",
        description="The text of the page shown where the chat page itself cannot be served.",
        default="The chat page could not be loaded. Please try again later.",
    ),
)

_DRAWN_BY_THE_PAGE: Final = (*_REFUSED_REQUESTS, *_ATTACHMENTS, *_CONVERSATION)

#: The replies the web channel words itself.
WEB_REPLY_TEXTS: Final = (*_DRAWN_BY_THE_PAGE, *_REFUSAL_PAGES)

#: Every reply the chat page draws, the platform's among them, by code.
PAGE_REPLY_CODES: Final = (
    *(declaration.code for declaration in _DRAWN_BY_THE_PAGE),
    "answer_rejected",
    "answer_rejected_final",
    "form_update_failed",
    "network_error",
    "question_unavailable",
    "question_already_answered",
    "question_closed",
    "question_expired",
    "field_required",
    "field_type_integer",
    "field_type_number",
    "field_type_boolean",
    "field_type_array",
    "field_type_string",
    "field_type_other",
    "field_format_email",
    "field_format_date",
    "field_format_time",
    "field_format_date_time",
    "field_format_datetime_local",
    "field_pattern",
    "field_other",
    "field_min_length",
    "field_max_length",
    "field_minimum",
    "field_maximum",
    "field_min_items",
    "field_max_items",
    "field_enum",
    "field_min_date",
    "field_max_date",
    "field_date_unavailable",
    "field_range_order",
    "field_range_order_time",
    "field_range_span",
    "field_range_span_min",
    "field_range_span_max",
)


async def chat_replies(identity: str, visitor_id: str | None, locale: str | None) -> ResolvedReplyTexts:
    """The replies of one visitor's conversation on the web route ``identity``.

    Before a session there is no conversation: ``visitor_id`` is ``None`` and ``locale``, the
    browser's language, picks theirs.
    """
    return await tai42_app.conversations.reply_texts(
        channel=CHANNEL_NAME, our_identity=identity, client_address=visitor_id, inbound_locale=locale
    )


def page_replies(replies: ResolvedReplyTexts) -> dict[str, dict[str, Any]]:
    """What the chat page fills its replies from: each code's text, language and counted mark."""
    return {code: replies.template(code).model_dump(mode="json") for code in PAGE_REPLY_CODES}
