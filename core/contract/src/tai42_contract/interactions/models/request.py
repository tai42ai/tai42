"""The durable ``ask`` question model.

``InteractionRequest`` is the one durable question written to a per-group stream, with
its per-answer-format payload validation and its sync/async park discipline.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, field_validator, model_validator

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.interactions.caller_ask_landing import CallerAskLanding
from tai42_contract.interactions.continuation import DeliveryAddress
from tai42_contract.interactions.follow_up import RunFollowUp
from tai42_contract.interactions.models.deferred_binding import DeferredBinding
from tai42_contract.interactions.models.form_dates import check_form_date_rules
from tai42_contract.interactions.models.form_reactions import FormReactions
from tai42_contract.interactions.models.formats import AnswerFormat, AnswerMismatchPolicy
from tai42_contract.interactions.models.forms import (
    FormData,
    FormPage,
    check_form_data,
    check_form_pages,
    check_form_property_names,
    check_form_reactions,
    check_form_wording_fields,
)
from tai42_contract.interactions.models.media import MediaItem, check_media_list, media_as_sent
from tai42_contract.interactions.models.wording import Wording, check_wording_for_ask
from tai42_contract.ownership.record_frame import RecordFrame
from tai42_contract.preset_stages import PresetParkStages
from tai42_contract.states import StateContext
from tai42_contract.time_zone import normalize_optional_time_zone

# Cap on the question text stored verbatim into the interaction state hash and the
# per-group stream — a prompt authored by a server tool, so a few KB is generous.
# Bounds the durable record and its replay, a wire-contract property, so it is a
# constant, never a setting; an over-cap question is refused loudly.
QUESTION_MAX_CHARS = 8192


def _check_select_payload(payload: dict[str, Any]) -> None:
    options = payload.get("options")
    if not options:
        raise ValueError("select answer_format requires non-empty options")
    # SELECT carries its answer set and the OPTIONAL per-send ``wording`` catalogue (its choice
    # chapter labels the control that opens the list). Form-only keys (data/pages) and any other
    # extra are a caller bug, refused rather than silently ignored.
    extra = set(payload) - {"options", "wording"}
    if extra:
        raise ValueError(
            f"select answer_format payload carries only options and an optional wording, got extra {sorted(extra)}"
        )


def _check_form_payload(payload: dict[str, Any], wording: Wording | None) -> None:
    schema = payload.get("schema")
    if not schema:
        raise ValueError("form answer_format requires a schema")
    # Per-send prefill/options, stepped pages and reaction triggers are validated ONCE
    # here, the single seam every ask door flows through, against the form's own schema.
    data = payload.get("data")
    pages = payload.get("pages")
    reactions = payload.get("reactions")
    if (data is not None or pages is not None or reactions is not None) and not isinstance(schema, dict):
        raise ValueError("form data/pages/reactions require an object schema")
    schema_obj = cast("dict[str, Any]", schema)
    data_model = FormData.model_validate(data) if data is not None else None
    if isinstance(schema, dict):
        check_form_property_names(schema_obj)
        check_form_date_rules(schema_obj)
        check_form_data(schema_obj, data_model)
    page_models = [FormPage.model_validate(page) for page in cast("list[Any]", pages)] if pages is not None else None
    if page_models is not None:
        check_form_pages(schema_obj, page_models)
    if reactions is not None:
        check_form_reactions(schema_obj, page_models, FormReactions.model_validate(reactions))
    # The form's per-field words must each name a declared property that draws a choice list,
    # cross-checked here against the schema and the per-send option lists (the shared chokepoint).
    if wording is not None and wording.form is not None and wording.form.fields:
        check_form_wording_fields(schema_obj, data_model, wording.form.fields)


def _check_external_payload(payload: dict[str, Any]) -> None:
    url = payload.get("url")
    # The external surface is reached through this url; a non-str or empty
    # value would leave the caller with no place to send the human.
    if not isinstance(url, str) or not url:
        raise ValueError("external answer_format requires a non-empty string url in format_payload")


def _check_free_payload(payload: dict[str, Any] | None) -> None:
    # FREE accepts any JSON answer; its only optional payload key is a ``schema`` the
    # answer is checked against when present. Any other key is a caller bug.
    if payload is not None:
        extra = set(payload) - {"schema"}
        if extra:
            raise ValueError(f"free answer_format payload carries only an optional schema, got extra {sorted(extra)}")


def _check_text_payload(payload: dict[str, Any] | None) -> None:
    # TEXT carries no payload EXCEPT an OPTIONAL ``options`` list of suggested replies (a tapped
    # option submits its own text as the free-text answer, which stays unconstrained, unlike
    # SELECT, where options ARE the answer set) and the OPTIONAL per-send ``wording`` catalogue.
    # Any other key is a caller bug.
    if payload is not None:
        extra = set(payload) - {"options", "wording"}
        if extra:
            raise ValueError(
                f"text answer_format payload carries only optional options and wording, got extra {sorted(extra)}"
            )
        options = payload.get("options")
        if options is not None and not options:
            raise ValueError("text answer_format options must be a non-empty list when present")


def _check_confirm_payload(payload: dict[str, Any] | None) -> None:
    # CONFIRM carries no payload EXCEPT the OPTIONAL per-send ``wording`` catalogue. Any other key
    # is a caller bug.
    if payload is not None:
        extra = set(payload) - {"wording"}
        if extra:
            raise ValueError(f"confirm answer_format payload carries only optional wording, got extra {sorted(extra)}")


def _check_external_answer_payload(payload: dict[str, Any] | None) -> None:
    # The answer-check view of an EXTERNAL ask: only the optional ``schema`` the answer is
    # checked against; the delivery keys (``url``, ``verifier``) are not part of it.
    if payload is not None:
        extra = set(payload) - {"schema"}
        if extra:
            raise ValueError(
                f"external answer_format answer payload carries only an optional schema, got extra {sorted(extra)}"
            )


def check_format_payload(answer_format: AnswerFormat, payload: dict[str, Any] | None, *, durable: bool) -> None:
    """Refuse a ``format_payload`` that does not fit ``answer_format``; raise ``ValueError`` naming the fault.

    ``durable=True`` checks the payload a stored question carries, EXTERNAL's delivery ``url``
    included; ``durable=False`` checks the answer-check view of a question, where EXTERNAL carries
    only its optional ``schema``.
    """
    # The per-send ``wording`` rides every channel-deliverable format in the payload; parse it once
    # so the per-format shape check (``form`` cross-checks its field words) and the shared admission
    # check both read the one validated model. The answer-check view strips wording from its payload,
    # so there it is None and the admission is a no-op.
    wording = Wording.model_validate(payload["wording"]) if payload and payload.get("wording") is not None else None
    if answer_format is AnswerFormat.SELECT:
        _check_select_payload(payload or {})
    elif answer_format is AnswerFormat.FORM:
        _check_form_payload(payload or {}, wording)
    elif answer_format is AnswerFormat.EXTERNAL:
        if durable:
            _check_external_payload(payload or {})
        else:
            _check_external_answer_payload(payload)
    elif answer_format is AnswerFormat.TEXT:
        _check_text_payload(payload)
    elif answer_format is AnswerFormat.CONFIRM:
        _check_confirm_payload(payload)
    elif answer_format is AnswerFormat.FREE:
        _check_free_payload(payload)
    # Admit each ``wording`` member only on a send the format draws its control or sentence on —
    # the one admission table, shared with the delivery frame. FREE draws no platform text, so it
    # carries no wording (refused above as an extra key).
    if wording is not None and answer_format is not AnswerFormat.FREE:
        check_wording_for_ask(
            wording,
            answer_format.value,
            has_options=bool((payload or {}).get("options")),
            has_pages=(payload or {}).get("pages") is not None,
        )


def check_addressing(
    *,
    to: str,
    mode: str,
    question: str,
    payload: dict[str, Any] | None,
    answer_format: str,
    session: str | None,
) -> None:
    """Reject every bad ``to`` addressing combination — the one rule the model validator and the ask door share.

    A ``caller`` ask parks the asking run and is resolved by another run out of band, so it cannot
    block synchronously and needs either a question or a payload. A ``user`` ask of a run that is
    no session has no resolving run, so ``payload`` and the unconstrained ``free`` format are both
    refused; a session's ask (``session`` set) is resolved by the session's owner on the answer
    door, so it admits both. Each violated rule raises ``ValueError`` loudly, so neither a durable
    record nor an ask call can ever hold an invalid addressing combination.
    """
    if to == "caller":
        if mode != "async":
            # A caller ask parks the asking run and is resolved out of band, so a blocking sync wait
            # can never be answered.
            raise ValueError("to='caller' requires mode='async' (a caller ask cannot block synchronously)")
        if not question and payload is None:
            # A caller ask with no question text carries its intent in ``payload``; both empty leaves
            # the resolving run nothing to act on.
            raise ValueError("to='caller' requires a question or a payload")
    elif session is not None:
        if not question and payload is None:
            # A structured ask's payload is its question; both empty leaves the owner nothing to read.
            raise ValueError("a session's ask requires a question or a payload")
    else:
        if payload is not None:
            # ``payload`` is the caller-ask channel to another run; a user ask of a run that is no
            # session has no resolving run to hand it to.
            raise ValueError("payload is only valid with to='caller' or on a session's ask")
        if answer_format == "free":
            # FREE is the unconstrained structured answer; outside a session a human answer door
            # renders a typed surface (text/confirm/select/form/external), never free JSON.
            raise ValueError("answer_format 'free' is only valid with to='caller' or on a session's ask")


class InteractionRequest(BaseModel):
    """The durable question. One per stream entry."""

    interaction_id: str
    group_id: str
    question: str
    answer_format: AnswerFormat = AnswerFormat.TEXT
    format_payload: dict[str, Any] | None = None
    # Who the question is addressed to. ``user`` (the default) is a human answered
    # through the inbox/callback/channel surfaces. ``caller`` is another RUN: the ask
    # carries no out-of-band delivery — it parks the asking run and its answer is handed
    # back by the run that resolves it (subject-tracked). A ``caller`` ask is always
    # async (a sync one is refused) and its every question field is shape-checked but no
    # delivery/notification is performed.
    to: Literal["user", "caller"] = "user"
    # A structured payload a ``caller`` ask hands to the resolving run, or a session's ask hands
    # its owner, in place of (or beside) the question text. Forbidden on a ``user`` ask of a run
    # that is no session; when given, ``question`` may be empty. None for a plain question.
    payload: dict[str, Any] | None = None
    # What the expiry reaper does when a parked ask's deadline lapses unanswered.
    # ``kill`` (the default) tears the whole run chain down; ``resume`` resumes the
    # continuation with the expiry marker. Read only for an async park.
    on_expiry: Literal["kill", "resume"] = "kill"
    # What a channel-delivered ask does with a participant reply it REFUSES: ``retry``
    # (default — keep the ask parked and tell the participant what's expected) or ``bridge`` (treat an
    # unmatched reply as a digression — keep the ask parked with no notice and hand the reply to
    # the conversation as a fresh routed turn). Set per ask by the tool author; the default is a
    # zero-behavior-change for every existing ask.
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY
    # The caller's words for this send's platform-drawn texts (buttons, headings, message lines,
    # answer-page sentences, status copy), grouped by what each decorates
    # (:class:`~tai42_contract.interactions.models.wording.Wording`). Each member is admitted only
    # on a send that draws it (the admission table), cross-checked against ``answer_format`` by the
    # model validator. None -> every surface shows its own word.
    wording: Wording | None = None
    # The IANA time zone of the people asked, read where a surface knows no better: a date and time
    # answered without an offset is read in it. None -> not given.
    time_zone: str | None = None
    reply_to: str
    created_at: datetime
    timeout_at: datetime
    # When set, the answer body is treated as sensitive (credentials, personal
    # data) and is never persisted into the answered state — the blocked caller
    # still receives the full answer through the reply channel, but the durable
    # record keeps only the answered status. Set per question by the tool author.
    sensitive: bool = False
    # Name of the registered channel that delivered this question out-of-band;
    # None means the question surfaced in the inbox only. Set by the asking
    # side when the question is raised with a channel, so consumers can
    # attribute the medium the answer arrived through.
    channel: str | None = None
    # The channel delivery address the asking side passed for this question (a
    # chat id, phone number, ...) — display/binding attribution on the operator
    # feed, a WHERE, never an authorization axis. None when no address was
    # passed; a set value is a non-blank string (the helper rejects blanks).
    recipient: str | None = None
    # The identity the channel delivery went FROM: the sending identity of the conversation
    # the question was asked in, set by the asking side when the ask's channel and recipient
    # are that conversation's, never caller-supplied. A take-down resolves the channel's
    # address from it and ``recipient`` exactly as the delivery did. None -> the channel's
    # own default identity; a set value is a non-blank string.
    sender_identity: str | None = None
    # The conversation route the delivery is made on, set by the asking side together with
    # ``sender_identity``; the delivery uses that route's connection. None -> no route, the
    # channel's default connection; a set value is a non-blank string.
    route_name: str | None = None
    # The run/thread that raised this question — the background tool-run id
    # stamped when the question is asked inside a tool run, None outside one. It
    # attributes a pending question and lets programmatic answering bind it to
    # the originating run. A set value is a non-blank string.
    origin: str | None = None
    # The principal the question is addressed to; the write clamp decides it by
    # the asker's role (unset: a non-administrator's ask addresses their own
    # principal, an administrator's none). This is the isolation axis, distinct
    # from ``channel``/``reply_to`` delivery addressing — it is a who, not a where.
    audience: str | None = None
    # The kind of the principal ``audience`` names, resolved by the write clamp from that
    # principal's row at the write; None exactly where ``audience`` is.
    audience_kind: PrincipalKind | None = None
    # The minted key the raising run was bound as, stamped from its bound identity and never taken
    # from a caller; None for a run bound as an account. A restricted key reads the asks whose
    # ``key`` it is.
    key: str | None = None
    # The session whose ask this is, stamped from the raising run; None for an ask of a run that
    # is no session.
    session: str | None = None
    # Display-only media shown WITH the question: images and links the human sees when
    # reading it. It never becomes part of the answer. It renders in the inbox AND, on a
    # channel-delivered ask, is forwarded on ``ChannelDelivery.media`` to the channel plugin
    # (a data:image served reference is absolute on that path so a vendor can fetch it
    # off-origin). None means no media; a present list is non-empty (a present-but-empty list
    # is a caller bug). Set per question by the tool author.
    media: list[MediaItem] | None = None
    # Wait discipline. ``sync`` blocks the asking caller until the answer or the
    # timeout; ``async`` PARKS the caller — the ask returns a SuspendedInteraction
    # and a later answer/expiry resumes work by invoking ``continuation_tool`` as
    # ``continuation_identity``. Both continuation fields are required iff async
    # and forbidden iff sync.
    mode: Literal["sync", "async"] = "sync"
    # async only: the registered tool NAME run when the answer arrives or the
    # question expires — resolved through the platform tool registry, carrying no
    # resuming-driver state.
    continuation_tool: str | None = None
    # async only: the ``user_id`` of the identity bound when the run parked (a minted
    # key's or an account's) the continuation runs AS — rebound with its captured
    # fingerprint at answer time, never the answerer's identity.
    continuation_identity: str | None = None
    # The ambient state context the ORIGINAL turn deposited, carried verbatim across
    # the park so the resumed run's state writes complete their provenance from the
    # same door — one generic snapshot (a later resume attribution joins the same
    # field). None when the park ran under no state context.
    continuation_state_context: StateContext | None = None
    # The caller-ask landing the door that STARTED the run declared, captured verbatim across the
    # park so the out-of-band resume re-establishes the SAME declaration and a re-ask during the
    # resume is judged by it (a park under an absent landing is only ever a user ask — a caller ask
    # there fails at the seam before it parks). None when the run carried no declaration.
    caller_ask_landing: CallerAskLanding | None = None
    # async + FORM only: the registered tool NAME run via ``run_tool`` when the open form
    # reacts — a field named in ``format_payload["reactions"]`` changes, a named page
    # advances, or the form is submitted. It runs under ``continuation_identity`` /
    # ``continuation_state_context`` (the same rebound identity and state context the
    # continuation uses), so a reacting form MUST be ``mode="async"`` with ``answer_format``
    # FORM — the model validator raises loudly otherwise. The skeleton wires the run; the
    # request only carries the name. None is a static (non-reacting) form, exactly today's
    # behavior. A set value is a non-blank string.
    reaction_tool: str | None = None
    # The ambient tool/agent call chain at ask time, outermost first, WITHOUT the
    # ask-performing frame itself — the parking run's own chain. A continuation
    # runner restores it on the one dispatch that resumes the parked run (passed as
    # ``continues_chain``), so a re-park records exactly this chain and each driver
    # level matches on the name it knows to any depth. Empty for a run that parked
    # outside any tool/agent frame.
    asked_by: list[str] = Field(default_factory=list)
    # The chain keys of the chained calls the parking run is nested under, outermost first — each a
    # call whose waiting caller the run's terminal re-enters through that caller's chain-delivery
    # tool. The platform admits a chain-delivery fire for one of them only from inside its own drive
    # of this interaction (its resume, kill or give-up). A re-park inherits the lineage of the
    # interaction being resumed. Empty when the run is nested under no chained call.
    chain_keys: list[str] = Field(default_factory=list)
    # The RUN's durable out-of-band delivery address — the ``DeliveryAddress`` the door
    # that STARTED the run bound as its completion, captured from the ambient run-delivery
    # context at park time. A PER-RUN fact: every ask of the run (``to="user"`` and
    # ``to="caller"``, nested included) stores the SAME address, so whichever ask drives
    # the run to its end delivers the outcome to the run's address. None
    # when the run started at a receiver-less door (a hook, schedule, background job, or
    # direct run) — then the outcome falls to the subject rung.
    delivery: DeliveryAddress | None = None
    # The delivery identity in force where the run asked: the run's own, a uuid4 minted once at
    # the outermost run start, or that of the run that answered it live and waits for it. A nested
    # run asks under the id of the run that started it. An end is delivered under this id unless
    # its driver names the run it is the end of. Captured with ``delivery`` at park time. None for
    # a sync ask (never parked); an async park always carries it (the persist raises without one).
    run_delivery_id: str | None = None
    # The state binding of the door that started the run, captured at park time so its UPDATES apply
    # once at the run's real terminal output rather than being dropped on the pause. Every ask of the
    # run carries the same one. None when the run started under no state binding.
    deferred_binding: DeferredBinding | None = None
    # The output stages of the preset dispatches this park sits under, captured at park time and
    # applied where each preset's result reappears after the resume: the answer, the resumed
    # drive's terminal, or a chained run's terminal. None when the park sits under no preset stage.
    deferred_output_stages: PresetParkStages | None = None
    # The records the asking run is dispatched under, outermost first, captured at park time and in force
    # again wherever the run goes on, so what it names is asked of the same owners. Empty for a run under none.
    record_frames: tuple[RecordFrame, ...] = ()
    # What follows the run's own end once it ends well, carried by every ask of the run. None when nothing does.
    follow_up: RunFollowUp | None = None
    # When the parked question expires. Distinct from ``timeout_at`` (the sync
    # wait budget) and mutually exclusive with a sync ``timeout`` at the ask
    # surface (see ``check_ask_timing``). Required for async (a park always carries
    # a deadline; the model validator rejects an async request without it); None
    # only on a sync question.
    expiry_at: datetime | None = None

    @field_validator("question")
    @classmethod
    def _check_question(cls, value: str) -> str:
        if len(value) > QUESTION_MAX_CHARS:
            raise ValueError(f"question must be at most {QUESTION_MAX_CHARS} characters, got {len(value)}")
        return value

    @field_validator("time_zone")
    @classmethod
    def _check_time_zone(cls, value: str | None) -> str | None:
        return normalize_optional_time_zone(value)

    @field_validator("media")
    @classmethod
    def _check_media(cls, value: list[MediaItem] | None) -> list[MediaItem] | None:
        if value is not None:
            check_media_list(value)
            return [media_as_sent(item) for item in value]
        return value

    @field_validator("reaction_tool")
    @classmethod
    def _check_reaction_tool(cls, value: str | None) -> str | None:
        # None is a static form; a named reaction handler is a non-blank tool name.
        if value is not None and not value.strip():
            raise ValueError("reaction_tool must be non-blank when set")
        return value

    @field_validator("created_at", "timeout_at")
    @classmethod
    def _ensure_tz_aware(cls, value: datetime) -> datetime:
        # A naive timeout_at compared against an aware ``now()`` raises TypeError
        # at use time; reject it here and normalize to UTC (same strictness as
        # ConnectionRecord).
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware (UTC)")
        return value.astimezone(UTC)

    @field_validator("expiry_at")
    @classmethod
    def _ensure_expiry_tz_aware(cls, value: datetime | None) -> datetime | None:
        # The async park deadline is compared against an aware ``now()`` by the
        # expiry reaper; a naive value would raise TypeError there. None stays None
        # (a sync question carries no deadline); a set value is reject-naive +
        # UTC-normalized, the same strictness as its ``created_at``/``timeout_at``
        # siblings.
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware (UTC)")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _check_audience_kind(self) -> InteractionRequest:
        if (self.audience is None) != (self.audience_kind is None):
            raise ValueError("audience_kind is set exactly when audience is")
        return self

    @model_validator(mode="after")
    def _check_payload(self) -> InteractionRequest:
        check_format_payload(self.answer_format, self.format_payload, durable=True)
        return self

    @model_validator(mode="after")
    def _check_addressing(self) -> InteractionRequest:
        # The durable record can never hold an invalid addressing combination on ANY construction path.
        check_addressing(
            to=self.to,
            mode=self.mode,
            question=self.question,
            payload=self.payload,
            answer_format=self.answer_format,
            session=self.session,
        )
        return self

    @model_validator(mode="after")
    def _check_reaction(self) -> InteractionRequest:
        # A reacting form runs its handler through ``run_tool`` under the continuation's
        # rebound identity and state context, which exist only for an async park, and the
        # reaction is a form update — so a named ``reaction_tool`` is valid only on an
        # async FORM ask. The handler + its triggers are two halves of ONE declaration:
        # a handler with no trigger could never fire, and triggers with no handler have
        # nothing to run — so neither is valid without the other. A reaction-fed CHOICE
        # field (``reactions.choices``) escapes the static membership check at submission,
        # so the submission MUST itself be checked by the reaction (``submitted``) — else
        # an unvetted value would pass unchecked. Each violated rule raises loudly rather
        # than persist an unrunnable or unsafe reaction. The reaction shape itself (named
        # fields/pages/choices) is validated by ``_check_form_payload`` above; this parses
        # the already-validated block only to cross-check it against ``reaction_tool``.
        is_form = self.answer_format is AnswerFormat.FORM
        reactions_raw = (self.format_payload or {}).get("reactions") if is_form else None
        reactions = FormReactions.model_validate(reactions_raw) if reactions_raw is not None else None
        if self.reaction_tool is not None:
            if self.answer_format is not AnswerFormat.FORM:
                raise ValueError("reaction_tool requires answer_format FORM")
            if self.mode != "async":
                raise ValueError(
                    "reaction_tool requires mode='async' "
                    "(it reuses the continuation's rebound identity and state context)"
                )
            if reactions is None or not reactions.has_trigger():
                raise ValueError(
                    "reaction_tool requires format_payload['reactions'] with at least one trigger "
                    "(a non-empty field_changed/page_advanced or submitted=True)"
                )
        elif reactions is not None:
            raise ValueError("format_payload['reactions'] requires a reaction_tool to run the reaction")
        if reactions is not None and reactions.choices and not reactions.submitted:
            raise ValueError(
                "reactions.choices requires reactions.submitted=True "
                "(a reaction-fed choice is type-checked only, so the consumer must check the submission)"
            )
        return self

    @model_validator(mode="after")
    def _check_continuation(self) -> InteractionRequest:
        if self.mode == "async":
            if self.continuation_tool is None:
                raise ValueError("async mode requires continuation_tool")
            if self.continuation_identity is None:
                raise ValueError("async mode requires continuation_identity")
            if self.expiry_at is None:
                # Without an ``expiry_at`` an async park is never expiry-indexed, so
                # the reaper can never fire its continuation — the idle TTL would drop
                # it silently. Require the deadline rather than persist an
                # unresumable park.
                raise ValueError("async mode requires expiry_at")
        else:
            if self.continuation_tool is not None:
                raise ValueError("sync mode carries no continuation_tool")
            if self.continuation_identity is not None:
                raise ValueError("sync mode carries no continuation_identity")
        return self
