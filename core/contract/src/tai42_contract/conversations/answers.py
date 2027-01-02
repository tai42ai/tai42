"""The turn outcome: an ordered ``AnswerPart`` list, its joined text, and ``ConversationAnswer``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tai42_contract.channels import MessageContent
from tai42_contract.interactions.models import (
    check_form_data,
    check_form_pages,
    check_form_wording_fields,
)

#: A turn's outcome kind. ``answered`` carries answer text; ``error`` carries generic client-safe
#: text, or none when the failed turn was not the participant's own and the target gave no reply;
#: ``silent`` is a deliberate no-reply and carries NO answer text.
#: ``merged`` (this message's text was carried into a later turn) and ``superseded`` (this
#: message was dropped in favour of a later turn) are answerless too and each name that turn
#: through ``successor_id``.
AnswerStatus = Literal["answered", "error", "silent", "merged", "superseded"]

#: Outcomes that carry no ``answer`` text and no ``parts``: a deliberate no-reply (``silent``) or
#: a message handed to a later turn (``merged``/``superseded``).
ANSWERLESS_ANSWER_STATUSES: frozenset[AnswerStatus] = frozenset({"silent", "merged", "superseded"})

#: Outcomes that name the turn that took this message's place through a required ``successor_id``.
SUCCESSOR_ANSWER_STATUSES: frozenset[AnswerStatus] = frozenset({"merged", "superseded"})


def _absent(value: object) -> bool:
    return value is None


class AnswerPart(MessageContent):
    """One message of an ordered multi-message answer — the platform's rich part shape.

    It mirrors :class:`ChannelNotification`'s CONTENT surface exactly (``message`` plus the
    optional ``media`` / ``location`` / ``template`` / ``options`` / ``sections`` / ``header``
    / ``footer`` / ``schema`` richer-send forms and their validators), MINUS the per-delivery
    routing fields (``recipient`` / ``sender_identity``) — those stay on the single delivery,
    never per part. The delivery machine sends each part as its own ``ChannelNotification``,
    in order, chunking the ``message`` text at the channel width and carrying the part's
    richer forms alongside it, exactly as a single notification does today. Every
    cross-field rule (content-only blank message, ``options`` XOR ``sections``, ``schema``
    excludes both, ``header``/``footer`` require a choice surface, ``template`` standalone) is
    the SHARED :func:`~tai42_contract.channels.check_interactive_composition`, so an authored
    part and a delivered notification can never diverge.

    A part is a NEW authoring surface, so it is STRICT FROM BIRTH: unknown keys are refused
    (``extra="forbid"``) rather than silently dropped. A tool route authors parts as a JSON
    array whose elements are each EITHER a plain string (shorthand for a text-only part) or a
    part object — both normalize to THIS one model. Frozen.

    ``message`` mirrors :class:`ChannelNotification.message`'s blank-vs-media RULE: non-blank BY
    DEFAULT, EXCEPT it may be blank for a MEDIA-ONLY part — a caption-less image with no text
    carrier. The admissible states are "``message`` non-blank" OR "blank ``message`` WITH non-empty
    ``media``"; a blank ``message`` and no media has nothing to deliver and is refused. ``options``
    REQUIRE a non-blank ``message`` (a tappable choice needs a prompt), and a ``template`` rides a
    non-blank ``message`` too — so a media-only part carries only ``media``. Unlike
    ``ChannelNotification`` (always constructed in code), a part is authored as JSON where the
    ``message`` key may be ABSENT, so it defaults to ``""`` — a media-only part is just ``{"media": …}``.

    ``delivery_text`` is the one field with no notification counterpart: set on a stored part whose
    ``message`` masks a live pairing code, it is the text the recipient is sent in its place. A
    delivery reads it; a part a recipient or a reader is served never carries it.
    """

    model_config = ConfigDict(extra="forbid")

    _noun: ClassVar[str] = "part"

    message: str = ""  # human-readable text; blank/omitted ONLY for a content-only part (media/location carries it)
    # The text sent in place of a masked ``message``; None -> ``message`` is what is sent.
    delivery_text: str | None = Field(default=None, exclude_if=_absent)

    @model_validator(mode="after")
    def _check_form_extras(self) -> AnswerPart:
        # ``data``/``pages`` and the ``form_tag`` enrich a form part's ``schema`` (prefill,
        # per-send option lists, stepped pages, the correlation tag), so they ride ONLY a part
        # that carries a ``schema`` — on any other part they name a form that is not there and
        # are refused loudly. When a form part carries ``data``/``pages``, each is cross-checked
        # against THIS part's ``schema`` (the same :func:`check_form_data`/:func:`check_form_pages`
        # the ask path's ``InteractionRequest`` runs), so a bad prefill is refused here rather
        # than delivered as a partly filled form. A form part's per-field words are cross-checked
        # against its schema and per-send option lists the same way.
        if self.schema is None:
            if self.data is not None:
                raise ValueError("data rides a form part (a part with a schema) only")
            if self.pages is not None:
                raise ValueError("pages ride a form part (a part with a schema) only")
            if self.form_tag is not None:
                raise ValueError("form_tag rides a form part (a part with a schema) only")
            if self.time_zone is not None:
                raise ValueError("time_zone rides a form part (a part with a schema) only")
            return self
        check_form_data(self.schema, self.data)
        if self.pages is not None:
            check_form_pages(self.schema, self.pages)
        if self.wording is not None and self.wording.form is not None and self.wording.form.fields:
            check_form_wording_fields(self.schema, self.data, self.wording.form.fields)
        return self

    def is_plain_text(self) -> bool:
        """Whether this part carries nothing beyond its ``message``.

        This is the case a single-message answer degenerates to (``parts`` then adds nothing
        over the joined ``answer`` and is dropped). A part carrying media, a location, a
        template, options, sections, a header, a footer, a schema or a delivery text is NOT
        plain text — it adds what the joined ``answer`` cannot carry.
        """
        return (
            self.media is None
            and self.location is None
            and self.template is None
            and self.options is None
            and self.sections is None
            and self.header is None
            and self.footer is None
            and self.schema is None
            and self.delivery_text is None
        )


def joined_answer_text(parts: Sequence[AnswerPart]) -> str:
    """The whole-text form of an ordered ``parts`` list.

    The NON-BLANK part messages joined with a blank line — the single string the whole-text readers
    (api-door callbacks, sync waits, transcripts) consume. A MEDIA-ONLY part (blank message)
    contributes NOTHING to the text, so an all-media answer joins to the empty string; the media
    itself rides ``parts``, which a parts-aware consumer delivers. The one definition both the wire
    :class:`ConversationAnswer` and the host record share, so the joined text can never diverge
    between them.
    """
    return "\n\n".join(part.message for part in parts if part.message.strip())


class ConversationAnswer(BaseModel):
    r"""The outcome of one conversation turn.

    The body POSTed (HMAC-signed) to an api-door row's ``callback_url`` AND the bounded
    sync-wait payload.

    ``message_id`` correlates it to the ``202``/``200`` the door returned. On
    ``status="error"`` the ``answer`` is generic client-safe text, never an internal
    detail, or absent (with no ``parts``) when the turn was not the participant's own and the
    target gave no reply; the record keeps the detail. On ``status="silent"`` the turn produced
    no reply and ``answer`` is absent.

    ``parts`` is the ordered list of :class:`AnswerPart` messages the turn produced when a
    single joined string would lose something — more than one message, or one message
    carrying media/options/a template. It is order-significant; when it is present ``answer``
    equals the parts' NON-BLANK MESSAGE texts joined with ``"\n\n"`` (:func:`joined_answer_text`).
    ``answer`` is the whole text, read by the consumers that take one string (api-door callbacks,
    sync waits, transcripts); ``parts`` is read by a consumer that delivers each part as its own
    message (with its media/options). A single PLAIN-TEXT answer carries
    ``parts=None`` (the joined ``answer`` says everything); a richer or multi-message answer
    carries the parts. An ALL-MEDIA answer (every part media-only) joins to the EMPTY string, so
    on ``answered``/``error`` a blank ``answer`` is admissible ONLY when ``parts`` carry the
    content — the media rides ``parts``.

    ``status="merged"`` / ``status="superseded"`` are ANSWERLESS overlap outcomes (no ``answer``,
    no ``parts``) that carry a ``successor_id``: the ``message_id`` of the turn that took this
    message's place — the turn that carried this message's text (``merged``) or the newer turn it
    was dropped in favour of (``superseded``). ``successor_id`` is set EXACTLY on those two
    outcomes and ``None`` on every other. Frozen.
    """

    model_config = ConfigDict(frozen=True)

    message_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    status: AnswerStatus
    answer: str | None = None
    parts: list[AnswerPart] | None = None
    # The message_id of the turn that took this message's place; set EXACTLY on
    # ``merged``/``superseded`` (validated non-blank there) and ``None`` on every other outcome.
    successor_id: str | None = None

    @model_validator(mode="after")
    def _answer_matches_status(self) -> ConversationAnswer:
        """``answered`` carries answer text; ``error`` carries it or nothing; the answerless carry none.

        The text is a string, possibly EMPTY for an all-media answer whose ``parts`` carry the
        content. A blank ``answer`` is admissible on ``answered``/``error`` ONLY when ``parts`` is
        present — otherwise there is nothing to deliver. An ``error`` with no ``answer`` (a failed
        turn owed no line) carries no ``parts`` either.
        """
        if self.status in ANSWERLESS_ANSWER_STATUSES:
            if self.answer is not None:
                raise ValueError(f"a {self.status} answer carries no answer text")
            return self
        if self.status == "error" and self.answer is None:
            if self.parts is not None:
                raise ValueError("an error answer with no answer text carries no parts")
            return self
        if self.answer is None:
            raise ValueError("an answered answer carries answer text (empty only for an all-media answer)")
        if not self.answer.strip() and not self.parts:
            raise ValueError("an answered/error answer with blank text must carry media-only parts")
        return self

    @model_validator(mode="after")
    def _parts_mirror_the_answer(self) -> ConversationAnswer:
        r"""A present ``parts`` list mirrors ``answer`` exactly and rides an ``answered``/``error`` outcome.

        The list is non-empty, never ``silent``, and its NON-BLANK part MESSAGE texts join with
        ``"\n\n"`` to exactly ``answer`` (a media-only part contributes nothing) — so the joined
        text a whole-text consumer reads and the ordered parts a parts-aware consumer delivers can
        never disagree. Each part's own shape (message-or-media, media/options/template
        exclusivity) is enforced by :class:`AnswerPart`.
        """
        if self.parts is None:
            return self
        if not self.parts:
            raise ValueError("parts must be a non-empty list when present")
        if self.status in ANSWERLESS_ANSWER_STATUSES:
            raise ValueError(f"a {self.status} answer carries no parts")
        if joined_answer_text(self.parts) != (self.answer or ""):
            raise ValueError("answer must equal the non-blank part messages joined with a blank line")
        return self

    @model_validator(mode="after")
    def _successor_matches_status(self) -> ConversationAnswer:
        """``merged``/``superseded`` name the turn that took this message's place; no other status does.

        ``successor_id`` is that turn's ``message_id`` — set (non-blank) EXACTLY on
        ``merged``/``superseded`` and ``None`` on every other outcome, so the pointer never dangles
        on an answered/error/silent turn nor goes missing where it must resolve the replacement.
        """
        if self.status in SUCCESSOR_ANSWER_STATUSES:
            if self.successor_id is None or not self.successor_id.strip():
                raise ValueError(f"a {self.status} answer requires a non-blank successor_id")
        elif self.successor_id is not None:
            raise ValueError(f"a {self.status} answer carries no successor_id")
        return self
