"""The turn outcome: an ordered ``AnswerPart`` list, its joined text, and ``ConversationAnswer``."""

from __future__ import annotations

import warnings
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tai42_contract.channels import (
    NOTIFICATION_MESSAGE_MAX_CHARS,
    ChannelTemplate,
    Option,
    OptionSection,
    check_footer,
    check_header,
    check_interactive_composition,
    check_options,
    check_sections,
)
from tai42_contract.interactions.models import (
    FormData,
    FormPage,
    LocationElement,
    MediaItem,
    Wording,
    check_form_data,
    check_form_pages,
    check_form_tag,
    check_form_wording_fields,
    check_media_list,
    media_as_sent,
)
from tai42_contract.time_zone import normalize_optional_time_zone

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


with warnings.catch_warnings():
    # The ``schema`` field intentionally shadows pydantic's deprecated
    # ``BaseModel.schema()`` alias (the current API is ``model_json_schema()``);
    # the field name matches the JSON-schema payload it carries. Suppress the
    # shadow warning at the definition site so every importer is safe regardless
    # of its own warnings config — narrowly matched, never a blanket ignore.
    warnings.filterwarnings("ignore", message='Field name "schema"', category=UserWarning)

    class AnswerPart(BaseModel):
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

        model_config = ConfigDict(frozen=True, extra="forbid")

        message: str = ""  # human-readable text; blank/omitted ONLY for a content-only part (media/location carries it)
        media: list[MediaItem] | None = None  # display media sent WITH the message; None -> none
        location: LocationElement | None = None  # a shared geographic point; None -> none
        template: ChannelTemplate | None = None  # out-of-window template send; None -> freeform
        options: list[Option] | None = None  # flat tappable options (reply/link); None -> none
        sections: list[OptionSection] | None = None  # a sectioned option list; None -> none
        header: MediaItem | None = None  # single media header above an interactive message; None -> none
        footer: str | None = None  # short trailing line under an interactive message; None -> none
        # The form answer schema for an ask-less form; the submission enters the conversation as
        # a participant message. Intentionally named ``schema`` (matches the payload it carries);
        # shadows the deprecated ``BaseModel.schema()`` alias, which this model never uses.
        schema: dict[str, Any] | None = None  # pyright: ignore[reportIncompatibleMethodOverride]
        # Per-send prefill/options layered over ``schema`` for THIS part's form, so a reply
        # part can open its form already filled in; ride ONLY a form part (``schema`` present).
        data: FormData | None = None
        # Stepped-form layout over ``schema``: each :class:`FormPage` names the top-level
        # properties on one step; ride ONLY a form part. Absent ``pages`` means one page.
        pages: list[FormPage] | None = None
        # Caller-set opaque per-send correlation for a form part: the channel carries it with
        # the form and hands it back BESIDE the submission on accept. The platform never
        # interprets it, only bounds it (:func:`check_form_tag`); rides ONLY a form part
        # (``schema`` present). None -> no tag.
        form_tag: str | None = None
        # The caller's words for this part's platform-drawn texts, grouped by what each decorates
        # (:class:`~tai42_contract.interactions.models.wording.Wording`). Each member is admitted
        # only on the surface that draws it (a form ``schema``, a flat ``options`` list, a sectioned
        # ``sections`` list), the shared admission the composition rule reads. None -> the surface's
        # own word.
        wording: Wording | None = None
        # The time zone of the people the form is sent to, an IANA key: what its dates and times are
        # read in where a surface does not know the person's own zone. Rides ONLY a form send.
        time_zone: str | None = None
        # The text sent in place of a masked ``message``; None -> ``message`` is what is sent.
        delivery_text: str | None = Field(default=None, exclude_if=_absent)

        @field_validator("time_zone")
        @classmethod
        def _time_zone_known(cls, value: str | None) -> str | None:
            return normalize_optional_time_zone(value)

        @field_validator("message")
        @classmethod
        def _message_valid(cls, value: str) -> str:
            # Mirrors ChannelNotification.message: length cap only here, with the blank-vs-media
            # rule decided in :meth:`_message_or_media` once every field is bound.
            if len(value) > NOTIFICATION_MESSAGE_MAX_CHARS:
                raise ValueError(
                    f"message must be at most {NOTIFICATION_MESSAGE_MAX_CHARS} characters, got {len(value)}"
                )
            return value

        @field_validator("media")
        @classmethod
        def _check_media(cls, value: list[MediaItem] | None) -> list[MediaItem] | None:
            if value is not None:
                check_media_list(value)
                return [media_as_sent(item) for item in value]
            return value

        @field_validator("options")
        @classmethod
        def _options_valid(cls, value: list[Option] | None) -> list[Option] | None:
            return check_options(value)

        @field_validator("sections")
        @classmethod
        def _sections_valid(cls, value: list[OptionSection] | None) -> list[OptionSection] | None:
            return check_sections(value)

        @field_validator("footer")
        @classmethod
        def _footer_valid(cls, value: str | None) -> str | None:
            return check_footer(value)

        @field_validator("header")
        @classmethod
        def _header_valid(cls, value: MediaItem | None) -> MediaItem | None:
            return check_header(value)

        @field_validator("schema")
        @classmethod
        def _schema_non_empty(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
            # Mirrors ChannelNotification: None means no form; a present schema is a non-empty
            # dict. The deep shape is the sender's shared channel-deliverable subset walk, never
            # re-implemented here.
            if value is not None and not value:
                raise ValueError("schema must be a non-empty dict when present")
            return value

        @field_validator("form_tag")
        @classmethod
        def _form_tag_bounded(cls, value: str | None) -> str | None:
            # Mirrors ChannelNotification: None means no tag; a present tag is bounded as pure
            # transport, the error naming the bound, never the value.
            if value is not None:
                check_form_tag(value)
            return value

        @model_validator(mode="after")
        def _check_composition(self) -> AnswerPart:
            # The SAME shared cross-field rules ChannelNotification enforces (including the per-send
            # ``wording`` admission), so the answer-authoring surface and the delivery frame
            # can never drift.
            check_interactive_composition(
                message=self.message,
                media=self.media,
                location=self.location,
                template=self.template,
                options=self.options,
                sections=self.sections,
                schema=self.schema,
                header=self.header,
                footer=self.footer,
                wording=self.wording,
                has_pages=self.pages is not None,
                noun="part",
            )
            return self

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
