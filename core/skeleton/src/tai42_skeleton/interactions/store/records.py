"""The store's durable record models.

The consumer-agnostic continuation-due hash written when an async park resolves, the kill-due hash a
kill writes and the settle-due hash an end owes a delivering channel, each read back for redelivery,
with their terminal-drop markers; and the waiting-outcome record a resumed run's terminal parks for
its subject.
"""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import TypeAdapter
from tai42_contract.channels import SettlementEnd, is_settlement_end
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    CallerAskLanding,
    DeferredBinding,
    InteractionResponse,
    RunFollowUp,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PresetParkStages
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import DeliveryAddress

from tai42_skeleton.utils.finite_json import finite_json

from .address import AskAddress


def decode_chain_keys(fields: dict[str, str]) -> list[str]:
    """The ``chain_keys`` (JSON) a state hash or a due / kill-due record carries; empty when the field is absent.

    The writers set the field only for a park nested under a chained call, so its absence is the
    empty lineage.
    """
    raw = fields.get("chain_keys")
    return json.loads(raw) if raw is not None else []


def decode_delivery(fields: dict[str, str]) -> DeliveryAddress | None:
    """The run's ``delivery`` address a stored hash carries; ``None`` when the field is absent."""
    raw = fields.get("delivery")
    return DeliveryAddress.model_validate_json(raw) if raw is not None else None


def decode_subjects(fields: dict[str, str]) -> dict[str, Any] | None:
    """The ``subjects`` descriptor a stored hash carries; ``None`` when the field is absent."""
    raw = fields.get("subjects")
    return json.loads(raw) if raw is not None else None


def decode_state_context(fields: dict[str, str]) -> StateContext | None:
    """The captured ``state_context`` a stored hash carries; ``None`` when the field is absent."""
    raw = fields.get("state_context")
    return StateContext.model_validate_json(raw) if raw is not None else None


def subjects_descriptor(candidates: SubjectCandidates) -> dict[str, Any]:
    """The compact subject descriptor denormalized onto a record so a delete path leaves the index.

    Holds the scope ``(target_kind, target_name)`` and the ``by_kind`` map of the subject keys the
    entry joined, so any path that removes the entry can drop it from every
    :meth:`~.keys._StoreKeys.subject_parks_key` set from a SINGLE stored field — without
    re-deriving the subjects from the full request.
    """
    return {
        "target_kind": candidates.target_kind,
        "target_name": candidates.target_name,
        "by_kind": dict(candidates.by_kind),
    }


def iter_subject_keys(descriptor: dict[str, Any]) -> list[tuple[ConversationTargetKind, str, str, str]]:
    """The ``(target_kind, target_name, kind, key)`` tuples a descriptor addresses, one per ``by_kind`` entry."""
    target_kind: ConversationTargetKind = descriptor["target_kind"]
    target_name: str = descriptor["target_name"]
    by_kind: dict[str, str] = descriptor["by_kind"]
    return [(target_kind, target_name, kind, key) for kind, key in by_kind.items()]


@dataclass(frozen=True, slots=True)
class AskHead:
    """What an ask's state hash says of it, read without its question."""

    status: str
    group_id: str
    address: AskAddress
    session: str | None
    response: InteractionResponse | None


@dataclass(frozen=True, slots=True)
class UnreadableQuestion:
    """A pending question whose stored record cannot be read: its id, its group, whom it is for, and why."""

    interaction_id: str
    group_id: str
    address: AskAddress
    error: str


@dataclass(frozen=True)
class ContinuationDue:
    """A durable continuation-due record read back for redelivery — self-contained and CONSUMER-AGNOSTIC.

    Carries a registered tool NAME, the generic answer the continuation runs with (the answer, the
    medium id of the message the answering reply quoted and the answer's ``params``), who resolved
    the park (``answered_by``: the answering principal's id, or the machinery's provenance), and the
    stored execution identity + key fingerprint. It carries no consumer-specific data.
    """

    interaction_id: str
    tool: str
    identity: str
    fingerprint: str
    answer: Any
    answered_by: str
    attempts: int
    # The moment (ms) the record's resume is owed by: one horizon after the claim, moved only by an
    # attempt that met a live drive.
    deadline_ms: int
    state_context: StateContext | None = None
    # The parking run's call chain (``InteractionRequest.asked_by``), so a reaper
    # redelivery restores the same chain the immediate fire did — passed as
    # ``continues_chain`` on the re-entry. Empty when the park carried no chain.
    asked_by: list[str] = field(default_factory=list)
    # The RUN's durable out-of-band address and its per-run delivery
    # identity, self-contained copies of the interaction's stored fields so the reaper's
    # DETACHED redelivery binds the address and re-establishes the run's delivery identity
    # without re-reading the request. ``None`` for a park that ran under no run-delivery
    # context (a receiver-less door) or a sync question.
    delivery: DeliveryAddress | None = None
    run_delivery_id: str | None = None
    # The door's caller-ask landing (the ``CallerAskLanding`` as a model), re-established around the
    # reaper's detached redelivery so a caller re-ask during that re-drive is judged by the same
    # declaration the park captured. None for a park the door declared nothing around.
    caller_ask_landing: CallerAskLanding | None = None
    # The state binding of the door that started the run, a self-contained copy of the park's stored
    # field so the reaper's detached redelivery applies the deferred UPDATES at the run's real
    # terminal without re-reading the request. ``None`` for a park that carried no state binding.
    deferred_binding: DeferredBinding | None = None
    # The chained calls the park is nested under (``InteractionRequest.chain_keys``), deposited
    # around the reaper's redelivery as the drive's resume lineage. Empty when nested under none.
    chain_keys: list[str] = field(default_factory=list)
    # The medium id of the message the answering reply quoted (never its text, resolved when the
    # continuation runs) and the answer's opaque ``params``. ``None`` when the answer carried none.
    reply_to_medium_message_id: str | None = None
    params: dict[str, str] | None = None
    # The output stages the park captured (``InteractionRequest.deferred_output_stages``), applied by
    # the reaper's redelivery where each preset's result reappears. ``None`` when it captured none.
    deferred_output_stages: PresetParkStages | None = None
    # The records the parking run is dispatched under and what follows its own end, in force around the redelivery.
    record_frames: tuple[RecordFrame, ...] = ()
    follow_up: RunFollowUp | None = None
    # The session a session's ask belongs to: its park names no run to deliver to. ``None`` for any other park.
    session: str | None = None
    # The moment (ms) the record's give-up stage opened, past ``deadline_ms``; ``None`` while its resume is owed.
    giveup_since: int | None = None

    @property
    def addressed_subjects(self) -> SubjectCandidates | None:
        """The subjects the park addressed; ``None`` where it captured no state context or its context names none."""
        return self.state_context.addressed_subjects() if self.state_context is not None else None


class ContinuationRetryDrop(enum.Enum):
    """The sole non-record outcome of ``claim_continuation_retry``.

    The due member's record TTL-expired past its retention horizon and the orphan index member
    was reconciled off — a permanent, terminal drop no further redelivery can ever fire. Distinct
    from ``None`` (not yet / no longer due — a benign no-op).
    """

    DROPPED = "dropped"


# The reaper states the resume abandoned, loudly, when the claim returns this.
CONTINUATION_DROPPED: Final = ContinuationRetryDrop.DROPPED

# The Redis TTL of each record the machinery owes a park, in horizons (the interactions idle TTL):
# a backstop past the record's ``deadline_ms`` and its bound, never its schedule.
KILL_DUE_TTL_HORIZONS: Final = 2
CONTINUATION_DUE_TTL_HORIZONS: Final = 3


class KillRetryDrop(enum.Enum):
    """The sole non-record outcome of ``claim_kill_retry`` when the kill-due record hash is gone.

    An orphan index member whose kill-due record TTL-expired (a backstop past the record's
    deadline): reconciled off the index, carrying no fields — distinct from ``None`` (not yet / no
    longer due). The reaper's close at the deadline reads the record's ``deadline_ms`` while it still
    exists; this marker is only the ancient-orphan reconcile.
    """

    DROPPED = "dropped"


KILL_DROPPED: Final = KillRetryDrop.DROPPED


class SettleRetryDrop(enum.Enum):
    """The sole non-record outcome of ``claim_settle_retry`` when the settle-due record hash is gone.

    The record lapsed at its deadline before a completion cleared it, leaving an orphan index member,
    which the claim reconciled off — distinct from ``None`` (not yet / no longer due).
    """

    DROPPED = "dropped"


SETTLE_DROPPED: Final = SettleRetryDrop.DROPPED


_RECORD_FRAMES: Final = TypeAdapter(tuple[RecordFrame, ...])


def dump_record_frames(frames: tuple[RecordFrame, ...]) -> str:
    """``frames`` as the state hash and the due record hold them."""
    return _RECORD_FRAMES.dump_json(frames).decode()


def load_record_frames(raw: str | None) -> tuple[RecordFrame, ...]:
    """The frames of ``raw``, none where the record holds none."""
    return () if raw is None else _RECORD_FRAMES.validate_json(raw)


def _continuation_due_mapping(
    tool: str,
    identity: str,
    fingerprint: str,
    answer: Any,
    state_context: str | None = None,
    asked_by: list[str] | None = None,
    delivery: str | None = None,
    run_delivery_id: str | None = None,
    caller_ask_landing: str | None = None,
    deferred_binding: str | None = None,
    chain_keys: str | None = None,
    reply_to_medium_message_id: str | None = None,
    params: dict[str, str] | None = None,
    deferred_output_stages: str | None = None,
    *,
    answered_by: str,
    deadline_ms: int,
    session: str | None = None,
    record_frames: str | None = None,
    follow_up: str | None = None,
) -> dict[str, str]:
    """The consumer-agnostic continuation-due record fields.

    Carries a registered tool NAME, the stored execution identity + key fingerprint, the generic
    answer (JSON-encoded so any answer shape — a scalar, the expiry sentinel, a form object —
    round-trips), who resolved the park (``answered_by``), a zeroed attempt count, the
    ``deadline_ms`` its resume is owed by, and the
    original door's state context (JSON) when the park carried one, so a redelivery keeps the same
    door/actor as the immediate fire. It also copies the parking run's call chain (``asked_by``,
    JSON) so a redelivery restores the same chain the immediate fire did, the chained calls it is
    nested under (``chain_keys``, JSON) so a redelivery deposits the same resume lineage, the
    captured preset output stages (``deferred_output_stages``, JSON) so a redelivery applies them, the
    records it runs under (``record_frames``, JSON) and what follows its end (``follow_up``, JSON),
    and the run's ``delivery`` address (JSON) and ``run_delivery_id`` when the park carried them,
    so the reaper's DETACHED redelivery binds the run's address and re-establishes its delivery
    identity without re-reading the request. The medium id of the message the answering reply
    quoted (never its text) and the answer's ``params`` (JSON) ride beside the answer when it
    carried them, and the ``session`` of a session's ask. It carries no consumer-specific data.
    Written into the SAME MULTI as the resolving claim, so the outbox enqueue commits atomically
    with the resolved state change — a crash can never leave a claimed answer with no due-record.
    """
    mapping = {
        "tool": tool,
        "identity": identity,
        "fingerprint": fingerprint,
        "answer": json.dumps(answer),
        "answered_by": answered_by,
        "attempts": "0",
        "deadline_ms": str(deadline_ms),
    }
    if asked_by:
        mapping["asked_by"] = json.dumps(asked_by)
    optional = {
        "state_context": state_context,
        "delivery": delivery,
        "run_delivery_id": run_delivery_id,
        "caller_ask_landing": caller_ask_landing,
        "deferred_binding": deferred_binding,
        "chain_keys": chain_keys,
        "reply_to_medium_message_id": reply_to_medium_message_id,
        "params": None if params is None else json.dumps(params),
        "deferred_output_stages": deferred_output_stages,
        "session": session,
        "record_frames": record_frames,
        "follow_up": follow_up,
    }
    mapping.update({name: value for name, value in optional.items() if value is not None})
    return mapping


@dataclass(frozen=True)
class KillTarget:
    """What a whole-run kill reads off the surviving record to tear a run down.

    ``kind`` is ``"park"`` (a pending ask), ``"running"`` (an answered/resuming entry — its state
    hash retained or only its continuation-due record left), ``"waiter"`` (a run that waits on a
    chained call, its door the record), or ``"outcome"`` (a completed run's waiting result).
    ``group_id`` is the pending park's group (for the prune's count cleanup),
    ``None`` for the other kinds. ``delivery`` (the run's out-of-band address),
    ``run_delivery_id`` and ``subjects`` (the descriptor) are the run's delivery identity the kill
    copies onto its durable record and delivers its terminal under — ``None`` when the run
    carried none (a receiver-less door, no subject). ``continuation_tool`` is the
    tool the park's continuation resumes through (the state hash's request, or the
    continuation-due record's ``tool``), copied onto the kill-due record so the kill knows which
    driver must own the park — ``None`` for an outcome, a waiting run or a park with no continuation.
    ``identity``,
    ``fingerprint`` and ``state_context`` are the park's continuation identity, its key fingerprint
    and its captured context, copied so the terminal's delivery runs in the park's continuation
    frame and the kill finishes what the context's turn held for the run's reply — ``None`` for an
    outcome or a park that captured none.
    """

    kind: Literal["park", "running", "waiter", "outcome"]
    group_id: str | None
    delivery: DeliveryAddress | None
    run_delivery_id: str | None
    subjects: dict[str, Any] | None
    continuation_tool: str | None = None
    identity: str | None = None
    fingerprint: str | None = None
    state_context: StateContext | None = None


@dataclass(frozen=True)
class KillDue:
    """A durable kill-due record read back for redelivery — the whole-run kill's outbox.

    Written in the kill's teardown MULTI and cleared only when its park was killed AND the platform's
    terminal delivery for the killed run committed. The settle a
    pruned park owes its channel is a record of its own (:class:`SettleDue`), never a condition of
    the terminal. Carries the killed run's OWN copied ``delivery`` address and
    ``run_delivery_id`` (so the terminal delivery and its dedup id survive the prune and a
    redelivery), the ``continuation_tool`` its park resumes through, the subject descriptor it subject-tracks a
    receiver-less terminal under, the removal ``reason``, the ``terminal`` the door named, the
    park's continuation ``identity``, ``fingerprint`` and ``state_context`` (so a redelivery
    delivers the terminal in the same continuation frame and finishes the same turn's held
    writes unmade), whether the door marks each pending question of the run withdrawn
    (``marks_withdrawn``, so a question a redelivery revokes is marked as the door's own are), and the
    ``deadline_ms`` the kill is owed by (moved only by an attempt that met a live drive), past which the
    reaper closes it. It carries no consumer-specific data.

    ``terminal`` is ``None`` where the kill ends the park's step alone: the run goes on in whoever waits
    for the step, so no terminal of it is delivered.
    """

    interaction_id: str
    reason: str
    attempts: int
    deadline_ms: int
    delivery: DeliveryAddress | None = None
    run_delivery_id: str | None = None
    subjects: dict[str, Any] | None = None
    terminal: str | None = PARK_COMPLETION_FAILED
    continuation_tool: str | None = None
    identity: str | None = None
    fingerprint: str | None = None
    state_context: StateContext | None = None
    marks_withdrawn: bool = False


def _kill_due_mapping(
    reason: str,
    deadline_ms: int,
    delivery: str | None = None,
    run_delivery_id: str | None = None,
    subjects: str | None = None,
    *,
    terminal: str | None = PARK_COMPLETION_FAILED,
    continuation_tool: str | None = None,
    identity: str | None = None,
    fingerprint: str | None = None,
    state_context: str | None = None,
    marks_withdrawn: bool = False,
) -> dict[str, str]:
    """The kill-due record fields.

    The removal ``reason``, the ``terminal`` the door named (always written, empty for none), a zeroed attempt
    count, the ``deadline_ms`` (the revoke plus one horizon) past which the reaper closes the kill,
    and — when the killed run carried them — the run's ``delivery`` address (JSON), its
    ``run_delivery_id``, its subject descriptor (JSON), its ``continuation_tool`` and the park's
    continuation ``identity``, ``fingerprint`` and ``state_context`` (JSON), and ``marks_withdrawn``
    (``"1"``, absent when false), so a detached redelivery kills the same park, delivers the same terminal and marks the
    same way without re-reading a state hash the kill already pruned. Written
    into the kill's teardown MULTI, so the outbox enqueue commits atomically with the prune.
    """
    optional = {
        "delivery": delivery,
        "run_delivery_id": run_delivery_id,
        "subjects": subjects,
        "continuation_tool": continuation_tool,
        "identity": identity,
        "fingerprint": fingerprint,
        "state_context": state_context,
        "marks_withdrawn": "1" if marks_withdrawn else None,
    }
    mapping = {"reason": reason, "terminal": terminal or "", "attempts": "0", "deadline_ms": str(deadline_ms)}
    mapping.update({name: value for name, value in optional.items() if value is not None})
    return mapping


def decode_kill_due(interaction_id: str, fields: dict[str, str]) -> KillDue:
    """The :class:`KillDue` a record's ``fields`` hold; a field every writer sets (``terminal``) is required."""
    return KillDue(
        interaction_id=interaction_id,
        reason=fields.get("reason", ""),
        attempts=int(fields["attempts"]),
        deadline_ms=int(fields["deadline_ms"]),
        terminal=fields["terminal"] or None,
        delivery=decode_delivery(fields),
        run_delivery_id=fields.get("run_delivery_id"),
        subjects=decode_subjects(fields),
        continuation_tool=fields.get("continuation_tool"),
        identity=fields.get("identity"),
        fingerprint=fields.get("fingerprint"),
        state_context=decode_state_context(fields),
        marks_withdrawn=fields.get("marks_withdrawn") == "1",
    )


@dataclass(frozen=True)
class SettleDue:
    """The settle a question's end owes the channel that delivered it — the channel settle's outbox.

    Written in the MULTI that ends a channel-delivered question before its deadline: the
    delivering ``channel``, the ``recipient`` and ``sender_identity`` its delivery carried, the
    ``end`` and the question's deadline ``timeout_at`` as its delivery carried it, past which nothing is owed.
    ``attempts`` counts the reaper's claims.
    """

    interaction_id: str
    channel: str
    recipient: str | None
    sender_identity: str | None
    end: SettlementEnd
    attempts: int
    timeout_at: datetime


def _settle_due_mapping(
    channel: str, recipient: str | None, sender_identity: str | None, end: SettlementEnd, timeout_at: datetime
) -> dict[str, str]:
    """The settle-due record fields: a zeroed attempt count; an address field the delivery named none of is absent."""
    mapping = {"channel": channel, "end": end, "attempts": "0", "timeout_at": timeout_at.isoformat()}
    if recipient is not None:
        mapping["recipient"] = recipient
    if sender_identity is not None:
        mapping["sender_identity"] = sender_identity
    return mapping


def decode_settle_due(interaction_id: str, fields: dict[str, str]) -> SettleDue:
    """The :class:`SettleDue` a record's ``fields`` hold; a field a writer always sets is required."""
    end = fields["end"]
    if not is_settlement_end(end):
        raise ValueError(f"settle-due record of {interaction_id!r} names no settlement end: {end!r}")
    return SettleDue(
        interaction_id=interaction_id,
        channel=fields["channel"],
        recipient=fields.get("recipient"),
        sender_identity=fields.get("sender_identity"),
        end=end,
        attempts=int(fields["attempts"]),
        timeout_at=datetime.fromisoformat(fields["timeout_at"]),
    )


@dataclass(frozen=True)
class WaitingOutcome:
    """A resumed run's terminal, parked for its subject — read back by whoever owns the subject.

    Keyed by the run's ``completion_id``. ``status`` is ``"finished"`` (the run succeeded) or
    ``"failed"`` (a give-up / kill); ``result`` is the terminal payload — the succeeded outcome
    for ``finished`` or the error for ``failed``. ``subjects`` is the descriptor the row is indexed
    under, so a take or an erasure drops the ``completion_id`` from every subject-parks set it
    joined. ``interaction_id`` (the resumed interaction whose terminal wrote the row) and
    ``run_delivery_id`` (the run's delivery identity) ride the row so the retention sweep's
    ``interactions_outcome_dropped_untaken`` event names the run. It carries no consumer-specific data.
    """

    completion_id: str
    status: Literal["finished", "failed"]
    result: Any
    subjects: dict[str, Any] | None = None
    interaction_id: str | None = None
    run_delivery_id: str | None = None


def _outcome_mapping(
    completion_id: str,
    status: Literal["finished", "failed"],
    result: Any,
    subjects: dict[str, Any],
    created_at_ms: int,
    interaction_id: str,
    run_delivery_id: str | None,
) -> dict[str, str]:
    """The waiting-outcome record fields.

    The per-run ``completion_id`` (the dedup key), the ``finished``/``failed`` status, the terminal
    ``result`` (JSON — the succeeded outcome or the error), the subject descriptor (JSON) the row is
    indexed under, the creation time (ms) the retention sweep ages the row against, the resumed
    ``interaction_id``, and the run's ``run_delivery_id`` when it carried one — the last two so the
    sweep's dropped-untaken event names the run that was dropped.
    """
    mapping = {
        "completion_id": completion_id,
        "status": status,
        "result": finite_json(result, f"the outcome of run {completion_id!r}"),
        "subjects": json.dumps(subjects),
        "created_at_ms": str(created_at_ms),
        "interaction_id": interaction_id,
    }
    if run_delivery_id is not None:
        mapping["run_delivery_id"] = run_delivery_id
    return mapping
