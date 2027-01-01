"""The replies the platform words itself, each a declaration: the one table of its built-in texts."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from tai42_contract.conversations import PluralForms, ReplyTextDeclaration


def _counting(code: str, description: str, *, counted: str, one: str, other: str) -> ReplyTextDeclaration:
    # A reply that counts ``counted``, in its two English forms.
    return ReplyTextDeclaration(
        code=code,
        description=description,
        default=PluralForms({"one": one, "other": other}),
        tokens=(counted,),
        plural_token=counted,
    )


_TURN_REPLIES: Final = (
    ReplyTextDeclaration(
        code="error",
        description="A message the person sent could not be handled.",
        default="Sorry, something went wrong handling your message. Please try again.",
    ),
    ReplyTextDeclaration(
        code="unavailable",
        description="The line is closed to the message: its session, its route or the route's key cannot take it.",
        default="This line is not available right now.",
    ),
    ReplyTextDeclaration(
        code="slow_down",
        description="The person sent more messages than the line takes for now.",
        default="You are sending messages faster than I can answer. Please wait a moment and try again.",
    ),
    ReplyTextDeclaration(
        code="rejected_unsupported_type",
        description="The message holds a kind of content the line does not take.",
        default="This content type is not supported here.",
    ),
    ReplyTextDeclaration(
        code="rejected_too_large",
        description="The file sent is over the size the line takes.",
        default="That file is too large to accept here.",
    ),
    ReplyTextDeclaration(
        code="rejected_could_not_receive",
        description="The attachment sent could not be fetched.",
        default="That attachment could not be received.",
    ),
    ReplyTextDeclaration(
        code="rejected_unreadable",
        description="The message sent could not be read.",
        default="That message could not be read. Please send it again.",
    ),
    ReplyTextDeclaration(
        code="rejected_choice_unavailable",
        description="The person tapped a choice that can no longer be read.",
        default="That choice is no longer available. Please type your reply as a message.",
    ),
)

_PAIRING_REPLIES: Final = (
    ReplyTextDeclaration(
        code="pairing_code",
        description="The person asked to link another conversation and is given a pairing code.",
        default=(
            "Your pairing code is {pairing_code}. Send it from your other conversation to link the two. "
            "It expires at {expires_at}."
        ),
        tokens=("pairing_code", "expires_at"),
        required_tokens=("pairing_code",),
    ),
    ReplyTextDeclaration(
        code="pairing_linked",
        description="The pairing code was taken and the two conversations are linked.",
        default="Done — this conversation is now linked to your other one.",
    ),
    ReplyTextDeclaration(
        code="pairing_unlinked",
        description="The person unlinked this conversation.",
        default="Done — this conversation is no longer linked.",
    ),
    ReplyTextDeclaration(
        code="pairing_not_linked",
        description="The person asked to unlink a conversation that is not linked.",
        default="This conversation is not linked to anything, so there is nothing to unlink.",
    ),
    ReplyTextDeclaration(
        code="pairing_code_invalid",
        description="The pairing code sent is unknown, expired or already used.",
        default="That pairing code is not valid. It may have expired or already been used.",
    ),
    ReplyTextDeclaration(
        code="pairing_code_own_conversation",
        description="The pairing code was sent back in the conversation it was given in.",
        default="This code was sent to you here. Send it from your other conversation to link the two.",
    ),
    ReplyTextDeclaration(
        code="pairing_link_unavailable",
        description="The conversations cannot be linked at this moment; the code is spent.",
        default=(
            "This conversation can't be linked right now. "
            "Please try again in a moment with a new code: send /link in your other conversation."
        ),
    ),
    ReplyTextDeclaration(
        code="pairing_unlink_unavailable",
        description="The conversation cannot be unlinked at this moment.",
        default="This conversation can't be unlinked right now. Please try again in a moment.",
    ),
)

_QUESTION_REPLIES: Final = (
    ReplyTextDeclaration(
        code="answer_rejected",
        description="An answer was refused and the person may answer again.",
        default="Sorry, that didn't match what the question expects. {reason} Please try again.",
        tokens=("reason",),
    ),
    ReplyTextDeclaration(
        code="answer_rejected_final",
        description="An answer was refused and the question is closed.",
        default="Sorry, that answer wasn't accepted and this question is now closed. {reason}",
        tokens=("reason",),
    ),
    ReplyTextDeclaration(
        code="no_reason_retry",
        description="The reason of a refused answer that may be given again, where nothing says more.",
        default="The answer wasn't in the expected format.",
    ),
    ReplyTextDeclaration(
        code="no_reason_final",
        description="The reason of a refused answer to a question now closed, where nothing says more.",
        default="The answer wasn't accepted.",
    ),
    ReplyTextDeclaration(
        code="form_refused",
        description="A form was sent with answers that do not fit it.",
        default="Invalid submission, please check your answers. {fields}",
        tokens=("fields",),
    ),
    ReplyTextDeclaration(
        code="form_update_failed",
        description="A form could not update itself after an answer in it.",
        default="Sorry, this form could not be updated right now. Please try again.",
        tokens=("reason",),
    ),
    ReplyTextDeclaration(
        code="form_submit_failed",
        description="A form could not be sent.",
        default="Submission failed, please try again.",
    ),
    ReplyTextDeclaration(
        code="network_error",
        description="The page could not reach the server.",
        default="Network error, please try again.",
    ),
    ReplyTextDeclaration(
        code="question_unavailable",
        description="The person opened or answered a question that is no longer there.",
        default="This question is no longer available.",
    ),
    ReplyTextDeclaration(
        code="question_already_answered",
        description="The person opened or answered a question that has its answer.",
        default="This interaction has already been answered.",
    ),
    ReplyTextDeclaration(
        code="question_closed",
        description="The person answered a question that was closed.",
        default="This question is closed and takes no more answers.",
    ),
    ReplyTextDeclaration(
        code="question_expired",
        description="The person answered a question whose time is over.",
        default="That question expired.",
    ),
)

_REASON_REPLIES: Final = (
    ReplyTextDeclaration(
        code="answer_not_text",
        description="The reason an answer was refused: the question takes a text.",
        default="answer must be a string",
    ),
    ReplyTextDeclaration(
        code="answer_not_yes_or_no",
        description="The reason an answer was refused: the question takes yes or no.",
        default="answer must be a boolean",
    ),
    ReplyTextDeclaration(
        code="answer_not_offered",
        description="The reason an answer was refused: it is none of the options offered.",
        default="answer must be one of {options}",
        tokens=("options",),
    ),
    ReplyTextDeclaration(
        code="answer_not_object",
        description="The reason a form was refused: what was sent is no set of fields.",
        default="answer must be an object",
    ),
    ReplyTextDeclaration(
        code="answer_unstorable_character",
        description="The reason an answer was refused: it holds a character that cannot be kept.",
        default="answer holds a character that cannot be stored ({character})",
        tokens=("character",),
    ),
    ReplyTextDeclaration(
        code="answer_schema",
        description="The reason an answer was refused, in the schema check's own words.",
        default="{detail}",
        tokens=("detail",),
    ),
    ReplyTextDeclaration(
        code="reaction_not_open",
        description="The reason a form could not update: it is no longer open.",
        default="interaction is not open",
    ),
    ReplyTextDeclaration(
        code="reaction_unsupported",
        description="The reason a form could not update: it is not one that updates itself.",
        default="interaction is not a reacting form",
    ),
    ReplyTextDeclaration(
        code="reaction_values_not_object",
        description="The reason a form could not update: what was sent is no set of fields.",
        default="reaction values must be an object",
    ),
    ReplyTextDeclaration(
        code="reaction_values_schema",
        description="The reason a form could not update: its values do not fit it, in the schema check's own words.",
        default="reaction values do not fit the schema: {detail}",
        tokens=("detail",),
    ),
)

_FIELD_REPLIES: Final = (
    ReplyTextDeclaration(
        code="field_required",
        description="A field that must be filled is empty.",
        default="This field is required",
    ),
    ReplyTextDeclaration(
        code="field_type_integer",
        description="A field takes a whole number and holds something else.",
        default="Enter a whole number",
    ),
    ReplyTextDeclaration(
        code="field_type_number",
        description="A field takes a number and holds something else.",
        default="Enter a number",
    ),
    ReplyTextDeclaration(
        code="field_type_boolean",
        description="A field takes yes or no and holds something else.",
        default="Choose yes or no",
    ),
    ReplyTextDeclaration(
        code="field_type_array",
        description="A field takes a list of choices and holds something else.",
        default="Choose from the offered options",
    ),
    ReplyTextDeclaration(
        code="field_type_string",
        description="A field takes text and holds something else.",
        default="Enter text",
    ),
    ReplyTextDeclaration(
        code="field_type_other",
        description="A field holds another kind of value than it takes.",
        default="Enter a value of the expected kind",
    ),
    ReplyTextDeclaration(
        code="field_format_email",
        description="A field takes an email address and holds something else.",
        default="Enter a valid email address",
    ),
    ReplyTextDeclaration(
        code="field_format_date",
        description="A field takes a date and holds something else.",
        default="Enter a date as YYYY-MM-DD",
    ),
    ReplyTextDeclaration(
        code="field_format_time",
        description="A field takes a time and holds something else.",
        default="Enter a time as HH:MM",
    ),
    ReplyTextDeclaration(
        code="field_format_date_time",
        description="A field takes a date and time with its time zone and holds something else.",
        default="Enter a date and time with its time zone",
    ),
    ReplyTextDeclaration(
        code="field_format_datetime_local",
        description="A field takes a date and a time and holds something else.",
        default="Enter a date and a time",
    ),
    ReplyTextDeclaration(
        code="field_pattern",
        description="A field's value is not written in the form the field asks.",
        default="This value is not in the expected form",
    ),
    ReplyTextDeclaration(
        code="field_other",
        description="A field's value breaks a rule no other reply names.",
        default="Not an accepted value",
    ),
    _counting(
        "field_min_length",
        "A text is shorter than the field takes.",
        counted="min",
        one="Enter at least {min} character",
        other="Enter at least {min} characters",
    ),
    _counting(
        "field_max_length",
        "A text is longer than the field takes.",
        counted="max",
        one="Enter at most {max} character",
        other="Enter at most {max} characters",
    ),
    ReplyTextDeclaration(
        code="field_minimum",
        description="A number is lower than the field takes.",
        default="Enter a number of at least {min}",
        tokens=("min",),
    ),
    ReplyTextDeclaration(
        code="field_maximum",
        description="A number is higher than the field takes.",
        default="Enter a number of at most {max}",
        tokens=("max",),
    ),
    _counting(
        "field_min_items",
        "Fewer options are chosen than the field takes.",
        counted="min",
        one="Choose at least {min} option",
        other="Choose at least {min} options",
    ),
    _counting(
        "field_max_items",
        "More options are chosen than the field takes.",
        counted="max",
        one="Choose at most {max} option",
        other="Choose at most {max} options",
    ),
    ReplyTextDeclaration(
        code="field_enum",
        description="A field's value is none of the options offered.",
        default="Choose one of the offered options",
    ),
    ReplyTextDeclaration(
        code="field_min_date",
        description="A date is before the first the field takes.",
        default="Choose a date on or after {min}",
        tokens=("min",),
    ),
    ReplyTextDeclaration(
        code="field_max_date",
        description="A date is after the last the field takes.",
        default="Choose a date on or before {max}",
        tokens=("max",),
    ),
    ReplyTextDeclaration(
        code="field_date_unavailable",
        description="A date is one the field does not offer.",
        default="That date is unavailable, choose another",
    ),
    ReplyTextDeclaration(
        code="field_range_order",
        description="A range ends on a date before its start.",
        default="The end date must be on or after the start date",
    ),
    ReplyTextDeclaration(
        code="field_range_order_time",
        description="A range ends on its start date at a time before its start.",
        default="The end time must be on or after the start time",
    ),
    ReplyTextDeclaration(
        code="field_range_span",
        description="A range is shorter or longer than the field takes, which names both limits.",
        default="Choose between {min} and {max} days",
        tokens=("min", "max"),
    ),
    _counting(
        "field_range_span_min",
        "A range is shorter than the field takes.",
        counted="min",
        one="Choose at least {min} day",
        other="Choose at least {min} days",
    ),
    _counting(
        "field_range_span_max",
        "A range is longer than the field takes.",
        counted="max",
        one="Choose at most {max} day",
        other="Choose at most {max} days",
    ),
)

#: Every reply the platform words itself, by code.
PLATFORM_REPLY_TEXTS: Final[Mapping[str, ReplyTextDeclaration]] = MappingProxyType(
    {
        declaration.code: declaration
        for declaration in (*_TURN_REPLIES, *_PAIRING_REPLIES, *_QUESTION_REPLIES, *_REASON_REPLIES, *_FIELD_REPLIES)
    }
)

__all__ = ["PLATFORM_REPLY_TEXTS"]
