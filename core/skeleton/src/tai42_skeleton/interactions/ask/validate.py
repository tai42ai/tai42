"""Up-front argument/combo validation for ``ask``.

Reject every bad argument combination and resolve the derived values (``fmt``, ``channel_obj``,
the addressee the write clamp resolves, normalized ``schema``) before any state is written.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.channels import Channel
from tai42_contract.channels.addresses import non_blank_address
from tai42_contract.hooks import TopicVerifierBinding
from tai42_contract.interactions import (
    AnswerFormat,
    FormData,
    FormReactions,
    QuestionFormat,
    check_addressing,
    check_ask_timing,
    check_format_payload,
)
from tai42_contract.time_zone import normalize_optional_time_zone
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.access_control.write_audience import Addressee, clamp_write_audience
from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.interactions.form_schema import (
    check_channel_form,
    check_form_time_zone,
    option_fields_of,
    validate_form_answer_schema,
)
from tai42_skeleton.interactions.form_shapes import prefilled_shape_errors
from tai42_skeleton.interactions.moving_dates import data_with_times_written, with_dates_written
from tai42_skeleton.interactions.schema_rules import check_answer_schema_rules

from .format_args import check_format_arguments, parse_answer_format
from .payload import answer_payload, normalize_schema


@dataclass(frozen=True)
class AskValidation:
    """The resolved outcome of the up-front validation.

    The parsed answer format, whether it is the external format, the resolved channel object
    (reused by delivery), the addressee the write clamp resolved (``None``: deployment-wide), the
    normalized schema, the validated verifier binding, and a form's prefill as it is stored.
    """

    fmt: AnswerFormat
    is_external: bool
    channel_obj: Channel | None
    addressee: Addressee | None
    schema: type[BaseModel] | dict[str, Any] | None
    verifier: TopicVerifierBinding | None
    data: Any = None


async def validate_ask_arguments(
    question: str,
    *,
    answer_format: str,
    options: list[str] | None,
    schema: type[BaseModel] | dict[str, Any] | None,
    data: Any,
    pages: Any,
    timeout: float | None,
    link: str | Callable[[str], Awaitable[str]] | None,
    verifier: TopicVerifierBinding | Mapping[str, Any] | None,
    channel: str | None,
    recipient: str | None,
    audience: str | None,
    mode: Literal["sync", "async"],
    expiry_at: datetime | None,
    to: Literal["user", "caller"],
    payload: dict[str, Any] | None,
    reaction_tool: str | None = None,
    reactions: Any = None,
    time_zone: str | None = None,
    session: str | None = None,
) -> AskValidation:
    """Reject every bad argument/combo before any state; resolve the derived values.

    Resolves ``fmt``, ``channel_obj``, the write-clamped addressee and the normalized ``schema``.
    ``time_zone`` is the zone a form's moving dates are counted in. ``session`` names the session
    whose ask this is: its channel is its door, which judges none of the ask's own arguments and is
    never checked for what it can render, since the delivery chooses the frame the channel takes.
    """
    check_addressing(to=to, mode=mode, question=question, payload=payload, answer_format=answer_format, session=session)
    fmt = _validate_timing_and_format(
        mode,
        timeout,
        expiry_at,
        answer_format,
        options,
        schema,
        data,
        pages,
        reaction_tool,
        reactions,
    )
    is_external = fmt is AnswerFormat.EXTERNAL
    time_zone = normalize_optional_time_zone(time_zone)
    if fmt is AnswerFormat.FORM and schema is not None:
        schema = with_dates_written(normalize_schema(schema), time_zone)
    # ``audience`` (the addressed identity) is validated loud and up front — a
    # blank/whitespace value can never address a real identity — mirroring the
    # ``notify_user`` guard so both surfaces reject it identically.
    if audience is not None and (not isinstance(audience, str) or not audience.strip()):
        raise ValueError("audience must be a non-empty identity")
    if session is None:
        channel_obj, schema = _validate_channel_args(
            channel, link, verifier, fmt, schema, question, recipient, reaction_tool, time_zone, data
        )
        if channel is None:
            schema = _answerable_form_schema(fmt, schema, reactions)
        binding = _validate_external_args(is_external, link, channel, schema, verifier, in_session=False)
    else:
        # A session's channel is its door, not an argument of the ask: the ask's own arguments are read as a
        # channel-less ask's, and the delivery decides what the channel takes.
        channel_obj = None if channel is None else validate_channel(channel)
        schema = _answerable_form_schema(fmt, schema, reactions)
        binding = _validate_external_args(is_external, link, None, schema, verifier, in_session=True)
    if fmt is AnswerFormat.FREE and schema is not None:
        # A FREE answer is checked against its schema; normalize it here so a bad schema fails
        # before any state is written.
        schema = normalize_schema(schema)
        check_answer_schema_rules(schema)
    if fmt is AnswerFormat.FORM and schema is not None and data is not None:
        data = _checked_prefill(schema, data, pages, reactions, time_zone)
    # The clamp reads the addressee's principal row, so it runs once every argument check passed.
    addressee = await clamp_write_audience(audience)
    return AskValidation(
        fmt=fmt,
        is_external=is_external,
        channel_obj=channel_obj,
        addressee=addressee,
        schema=schema,
        verifier=binding,
        data=data,
    )


def _validate_timing_and_format(
    mode: str,
    timeout: float | None,
    expiry_at: datetime | None,
    answer_format: str,
    options: Any,
    schema: Any,
    data: Any,
    pages: Any,
    reaction_tool: str | None,
    reactions: Any,
) -> AnswerFormat:
    """Validate the timing (sync ``timeout`` vs async ``expiry_at``) and the format's argument shape.

    ``options`` only on select/text, ``schema`` never on text/confirm/select,
    ``data``/``pages``/``reactions``/``reaction_tool`` only on form. The per-send ``wording`` members'
    per-format admission is the one admission table checked when the ``InteractionRequest`` is built.
    Returns the parsed :class:`AnswerFormat`.
    """
    check_ask_timing(timeout=timeout, expiry_at=expiry_at)
    if mode != "async" and expiry_at is not None:
        raise ValueError("expiry_at is only valid with mode='async'")
    if mode == "async" and expiry_at is None:
        # An async park with no deadline is never expiry-indexed, so the reaper could
        # never fire its continuation and the idle TTL would drop it silently — refuse
        # it up front rather than persist an unresumable park.
        raise ValueError("async mode requires expiry_at")
    fmt = parse_answer_format(answer_format)
    check_format_arguments(
        fmt,
        options=options,
        schema=schema,
        data=data,
        pages=pages,
        reactions=reactions,
        reaction_tool=reaction_tool,
    )
    return fmt


def _validate_channel_args(
    channel: str | None,
    link: Any,
    verifier: Any,
    fmt: AnswerFormat,
    schema: type[BaseModel] | dict[str, Any] | None,
    question: str,
    recipient: str | None,
    reaction_tool: str | None,
    time_zone: str | None = None,
    data: Any = None,
) -> tuple[Channel | None, type[BaseModel] | dict[str, Any] | None]:
    """Resolve and validate a caller-set ``channel`` (loud, up front).

    The channel owns delivery so ``link``/``verifier`` are forbidden, a form is deliverable only
    over a form-capable channel with a renderable schema, a reacting form only over a channel
    that advertises ``supports_form_reaction``, and a ``recipient`` needs a channel. Returns the
    resolved channel object (or ``None``) and the possibly-normalized schema.
    """
    if channel is None:
        if recipient is not None:
            # An address is meaningless without a channel to send on; the named
            # channel is what carries (and allowlist-validates) the recipient.
            raise ValueError("recipient requires a channel (an address is meaningless without one)")
        # A reacting form with no channel is served by the in-app reaction door (the
        # authenticated sibling of the answer door), so it is allowed here — no transport
        # gate, the inbox IS the transport.
        return None, schema
    channel_obj = validate_channel(channel)
    if link is not None:
        # The channel owns the delivery surface for every format.
        raise ValueError("link is forbidden when a channel is set (the channel owns delivery)")
    if verifier is not None:
        # A verifier checks the provider's signature on a request, and no channel's reply carries one.
        raise ValueError("verifier is forbidden when a channel is set (a channel's reply carries no signature)")
    if fmt is AnswerFormat.FORM:
        schema = _validate_channel_form(channel, channel_obj, schema, question, reaction_tool, time_zone, data)
    if recipient is not None:
        # Rejected up-front as a clean ValueError — never a post-persist pydantic
        # error from the delivery frame's own recipient validator. A tool argument may
        # be of any type; one that is no text is no address.
        non_blank_address(recipient if isinstance(recipient, str) else "", "recipient")
    return channel_obj, schema


def _answerable_form_schema(
    fmt: AnswerFormat, schema: type[BaseModel] | dict[str, Any] | None, reactions: Any
) -> type[BaseModel] | dict[str, Any] | None:
    """A form answered in the inbox: held to no channel subset, its schema one an answer can meet.

    A field named in the ``choices`` of ``reactions`` is judged by its type alone, so its own list refuses no answer.
    A channel form is held to that inside the subset walk. Returns the normalized schema.
    """
    if fmt is not AnswerFormat.FORM or schema is None:
        return schema
    normalized = normalize_schema(schema)
    choices = () if reactions is None else FormReactions.model_validate(reactions).choices
    validate_form_answer_schema(normalized, reaction_choices=choices)
    return normalized


def _checked_prefill(
    schema: type[BaseModel] | dict[str, Any], data: Any, pages: Any, reactions: Any, time_zone: str | None
) -> FormData:
    """``data`` with its times, prefilled and listed, in the one spelling an answer's are judged in.

    A prefilled value that breaks a rule its field's answer is judged by is refused; ``ValueError`` names the field.
    """
    data = data_with_times_written(normalize_schema(schema), FormData.model_validate(data), time_zone)
    payload = answer_payload(AnswerFormat.FORM, None, schema, data=data, pages=pages, reactions=reactions)
    check_format_payload(AnswerFormat.FORM, payload, durable=False)
    question = QuestionFormat(answer_format=AnswerFormat.FORM, format_payload=payload, time_zone=time_zone)
    errors = prefilled_shape_errors(question)
    if errors:
        raise ValueError(f"form data value for {errors[0].field!r} is refused by its schema: {errors[0].message}")
    return data


def _validate_channel_form(
    channel: str,
    channel_obj: Channel,
    schema: type[BaseModel] | dict[str, Any] | None,
    question: str,
    reaction_tool: str | None,
    time_zone: str | None = None,
    data: Any = None,
) -> type[BaseModel] | dict[str, Any] | None:
    """Validate a channel-delivered form by the one check of a channel form; returns the normalized schema.

    The schema is normalized once (pydantic model -> JSON schema) and carried forward so nothing re-normalizes it.
    """
    normalized = None if schema is None else normalize_schema(schema)
    refuse_unrenderable_channel_form(
        channel,
        channel_obj,
        normalized,
        question,
        option_fields=option_fields_of(None if data is None else FormData.model_validate(data)),
        reacting=reaction_tool is not None,
        time_zone=time_zone,
    )
    return normalized


def refuse_unrenderable_channel_form(
    channel: str,
    channel_obj: Channel,
    schema: dict[str, Any] | None,
    question: str,
    *,
    option_fields: Collection[str],
    reacting: bool,
    time_zone: str | None = None,
) -> None:
    """Refuse a form ``channel_obj`` cannot render: the machinery's one check of a channel form.

    The channel must advertise ``supports_form_delivery``; a REACTING form must ALSO advertise
    ``supports_form_reaction`` — a medium that cannot route a reaction's triggers back draws the form inert; and a
    given ``schema`` must fall in the channel-renderable subset plus the channel's own optional ``validate_form_schema``
    limits, read with the ``option_fields`` whose choices come with the send, and hold no date and time the channel
    would read without a zone (``time_zone`` is the ask's). Raises ``ValueError`` naming why.
    """
    if not getattr(channel_obj, "supports_form_delivery", False):
        raise ValueError(f"channel {channel!r} does not deliver form questions")
    if reacting and not getattr(channel_obj, "supports_form_reaction", False):
        raise ValueError(f"channel {channel!r} does not support reacting forms (supports_form_reaction)")
    if schema is not None:
        check_channel_form(channel_obj, schema, question, option_fields, time_zone)
        check_form_time_zone(channel, channel_obj, schema, time_zone)


def _validate_external_args(
    is_external: bool,
    link: Any,
    channel: str | None,
    schema: type[BaseModel] | dict[str, Any] | None,
    verifier: Any,
    *,
    in_session: bool,
) -> TopicVerifierBinding | None:
    """Validate the external/non-external combos; return the validated verifier binding.

    External needs a ``link`` (or, outside a session, a channel) and normalizes its optional schema + validates its
    optional verifier; a non-external format forbids both ``link`` and ``verifier``.
    """
    if is_external:
        if link is None and in_session:
            raise ValueError(
                "answer_format 'external' in a session requires a link: pass link, the session's channel stands in "
                "for none"
            )
        if link is None and channel is None:
            raise ValueError("answer_format 'external' requires a link (or a channel)")
        # For external, the schema is normalized here too so a bad schema fails BEFORE
        # the link builder does external work.
        if schema is not None:
            check_answer_schema_rules(normalize_schema(schema))
        return validate_verifier(verifier) if verifier is not None else None
    if link is not None:
        raise ValueError("link is only valid with answer_format 'external'")
    # A verifier authenticates the external server-to-server callback; on a
    # human-answerable format it would emit ``server_verified`` and make the UI
    # render a non-actionable card no human can ever answer.
    if verifier is not None:
        raise ValueError("verifier is only valid with answer_format 'external'")
    return None


def validate_verifier(verifier: Any) -> TopicVerifierBinding:
    """Validate ``verifier`` into a :class:`TopicVerifierBinding` naming a registered verifier, before any state.

    A binding of another shape (or a typo'd/unregistered name) would otherwise reach the callback
    door as a malformed binding — so this is a hard guard (``ValueError``), never a soft ignore.
    """
    try:
        binding = TopicVerifierBinding.model_validate(verifier)
    except ValidationError as exc:
        raise ValueError(
            f"verifier must be a {{'verifier': <name>, 'config': {{...}}}} binding: "
            f"{refusals_text(TopicVerifierBinding, exc)}"
        ) from None
    try:
        tai42_app.webhook_verifiers.get(binding.verifier)
    except Exception as exc:
        raise ValueError(f"unknown webhook verifier: {binding.verifier!r}") from exc
    return binding


def validate_channel(channel: Any) -> Channel:
    """Reject a malformed or unknown ``channel`` at ask-time, before any state is written.

    It must be a non-empty string naming a registered channel — an unknown name would otherwise
    persist a question no deliverer can ever push to a human, leaving the caller blocked until
    timeout. A hard guard (raise), never a soft ignore. Returns the resolved channel object;
    delivery reuses this exact validated instance, so a registry change between validation and
    delivery can never surface as a post-persist lookup failure.
    """
    return resolve_channel(channel)
