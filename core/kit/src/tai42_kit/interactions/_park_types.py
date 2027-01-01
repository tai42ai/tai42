"""The value types, errors and value codec of the park index (:mod:`tai42_kit.interactions.park_index`)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, cast, get_args

from pydantic import BaseModel
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    CallerAskLanding,
    ChainedResume,
    ResumeBuffered,
    ResumeHandedOff,
    RunEnd,
    RunFailed,
    SuspendedInteraction,
)

if TYPE_CHECKING:
    from tai42_kit.interactions.park_lease import DriveLease

# What a resolved step's record says it resolved as: ``terminal`` (the run ended), ``suspended`` (the run parked again),
# ``aborted`` (torn down by an abort or a kill).
Resolution = Literal["terminal", "suspended", "aborted"]
_RESOLUTIONS: Final[frozenset[str]] = frozenset(get_args(Resolution))


class ParkIndexError(RuntimeError):
    """Base of every park index failure."""


class DriveInProgressError(ParkIndexError):
    """Another worker holds the step's drive lease.

    Raised (never a benign return) so the platform keeps the caller's durable retry ticket and
    redelivers until the live drive completes or its lease lapses, when the next delivery drives the
    step, or ends it where its run had begun.
    """

    def __init__(self, thread_id: str, step: str) -> None:
        """Name the step."""
        self.thread_id = thread_id
        self.step = step
        super().__init__(f"a drive of thread {thread_id!r} step {step!r} is in progress elsewhere")


class LeaseLostError(ParkIndexError):
    """The caller no longer holds the drive lease its write is guarded by; another writer owns the step."""

    def __init__(self, thread_id: str, step: str) -> None:
        """Name the step."""
        self.thread_id = thread_id
        self.step = step
        super().__init__(f"the drive lease of thread {thread_id!r} step {step!r} was lost")


class DriveBegunError(ParkIndexError):
    """An earlier drive of the step began and recorded no end, so what it started may have run.

    Nothing of the run is started again; its driver ends it failed with this error.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, thread_id: str, step: str, began_at: datetime) -> None:
        """Name the step and the moment its drive began."""
        self.thread_id = thread_id
        self.step = step
        self.began_at = began_at
        super().__init__(
            f"the run went on from its answer at {began_at:%Y-%m-%dT%H:%M:%SZ} and was cut off before its end was "
            "recorded; what it started may have run, so it is not started again and the run ends failed "
            f"(thread {thread_id!r}, step {step!r})"
        )


class BarrierNotFoundError(ParkIndexError):
    """The barrier of a step an answer is for, or a park depends on, is gone: ended, expired or never written."""

    def __init__(self, thread_id: str, step: str) -> None:
        """Name the step."""
        self.thread_id = thread_id
        self.step = step
        super().__init__(f"no park barrier for thread {thread_id!r} step {step!r}")


class StepAlreadyResolvedError(ParkIndexError):
    """The barrier was finalized while an answer was being buffered into it; the step already resolved."""

    def __init__(self, thread_id: str, step: str) -> None:
        """Name the step."""
        self.thread_id = thread_id
        self.step = step
        super().__init__(f"thread {thread_id!r} step {step!r} already resolved")


class MemberAnsweredError(ParkIndexError):
    """A member already answered was given a different answer; the first stands and nothing is written."""

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, thread_id: str, step: str, member: str) -> None:
        """Name the step and its ``member``."""
        self.thread_id = thread_id
        self.step = step
        self.member = member
        super().__init__(f"{member!r} of thread {thread_id!r} step {step!r} was answered before, with another answer")


class WaitCycleError(ParkIndexError):
    """An answer's giver would wait for a step that itself waits for a run the giver is nested in; nothing is written.

    Each would then wait for the other alone, with no question left to answer.
    """

    def __init__(self, thread_id: str, step: str, key: str) -> None:
        """Name the step and the chain ``key`` it waits on, under which its answer's giver runs."""
        self.thread_id = thread_id
        self.step = step
        self.key = key
        super().__init__(
            f"thread {thread_id!r} step {step!r} waits for the call {key!r}, under which its answer is given: "
            "the run that answers it cannot wait for its end"
        )


class BarrierFieldsUnreadError(ParkIndexError):
    """A step's end was refused: its barrier holds a consumer field its caller had not read.

    Nothing was written and the caller's lease still holds the step, so the caller reads the barrier again, acts on
    the new fields, and ends the step naming them.
    """

    def __init__(self, thread_id: str, step: str) -> None:
        """Name the step."""
        self.thread_id = thread_id
        self.step = step
        super().__init__(f"the barrier of thread {thread_id!r} step {step!r} holds a field written since it was read")


class ParkIndexCorruptError(ParkIndexError):
    """A stored park index value does not have the shape the index writes."""


class ParkValueCodecError(ParkIndexError):
    """A value cannot be stored in, or read back from, the park index."""


class ResolutionMissingError(ParkIndexError):
    """A resolved tombstone points at a resolution record that is gone."""

    def __init__(self, thread_id: str, step: str) -> None:
        """Name the step."""
        self.thread_id = thread_id
        self.step = step
        super().__init__(f"thread {thread_id!r} step {step!r} is tombstoned as resolved but has no resolution record")


_CONTRACT_TYPES: Final[dict[str, type[BaseModel]]] = {
    "suspended_interaction": SuspendedInteraction,
    "resume_buffered": ResumeBuffered,
    "resume_handed_off": ResumeHandedOff,
    "run_failed": RunFailed,
    "run_end": RunEnd,
}
_PLAIN_TAG: Final[str] = "value"
_TAG_KEY: Final[str] = "__contract__"


def encode_value(value: Any) -> dict[str, Any]:
    """Encode a resolution value or a buffered answer as a tagged JSON mapping.

    A contract outcome type keeps its type across the store; any other pydantic model is refused,
    and a plain value must be JSON-serializable.

    Raises:
        ParkValueCodecError: The value is a non-contract model or is not JSON-serializable.
    """
    tag = next((tag for tag, model in _CONTRACT_TYPES.items() if type(value) is model), None)
    if tag is None and isinstance(value, BaseModel):
        raise ParkValueCodecError(
            f"park index values are JSON values or contract types; got {type(value).__qualname__}"
        )
    try:
        if tag is not None:
            return {_TAG_KEY: tag, "data": value.model_dump(mode="json")}
        json.dumps(value)
    except (TypeError, ValueError) as exc:
        raise ParkValueCodecError(f"park index value is not JSON-serializable: {exc}") from exc
    return {_TAG_KEY: _PLAIN_TAG, "data": value}


def decode_value(encoded: Any) -> Any:
    """Rebuild a value from its tagged mapping (:func:`encode_value`'s inverse).

    Raises:
        ParkValueCodecError: The mapping carries an unknown or missing tag, or no data.
    """
    tag = encoded.get(_TAG_KEY) if isinstance(encoded, dict) else None
    if not isinstance(encoded, dict) or "data" not in encoded or (tag != _PLAIN_TAG and tag not in _CONTRACT_TYPES):
        raise ParkValueCodecError(f"unknown park value tag {tag!r}")
    if tag == _PLAIN_TAG:
        return encoded["data"]
    return _CONTRACT_TYPES[tag].model_validate(encoded["data"])


@dataclass(frozen=True)
class Waiter:
    """A run that waits for a step's end: the routing its fire takes and the run it is of.

    ``routing`` is the chain routing bound around the dispatch the run made; its ``chain_key`` is the key the run parks
    on in its own driver's index. ``door_run_id`` is the run's delivery id, ``None`` for a run started outside any door;
    its door is the platform's to hold, under the chain key. ``holder_landing`` is the caller-ask declaration the run
    stood under as a holder, ``None`` where none was made: whether a caller ask of the step lands while nobody waits
    inline for it.
    """

    routing: ChainedResume
    door_run_id: str | None = None
    holder_landing: CallerAskLanding | None = None

    @property
    def chain_key(self) -> str:
        """The key the waiter parks on."""
        return self.routing.chain_key

    def encoded(self) -> str:
        """The waiter as the step's records hold it."""
        routing = {
            "delivery_tool": self.routing.delivery_tool,
            "chain_key": self.routing.chain_key,
            "asked_by": list(self.routing.asked_by),
        }
        landing = None if self.holder_landing is None else self.holder_landing.model_dump(mode="json")
        return json.dumps(
            {
                "routing": routing,
                "door_run_id": self.door_run_id,
                "holder_landing": landing,
            }
        )


def decode_waiters(key: str, encoded: str | None) -> tuple[Waiter, ...]:
    """The waiters a barrier or a record lists, in order.

    Raises:
        ParkIndexCorruptError: ``encoded`` is missing or a waiter of it lacks a part.
    """
    if encoded is None:
        raise ParkIndexCorruptError(f"park record {key!r} lists no waiters")
    waiters = []
    for text in json.loads(encoded):
        stored = json.loads(text)
        routing = stored.get("routing") if isinstance(stored, dict) else None
        if not isinstance(routing, dict) or not {"delivery_tool", "chain_key", "asked_by"} <= routing.keys():
            raise ParkIndexCorruptError(f"park record {key!r} lists a malformed waiter {text!r}")
        waiters.append(
            Waiter(
                ChainedResume(routing["delivery_tool"], routing["chain_key"], tuple(routing["asked_by"])),
                stored["door_run_id"],
                None if stored["holder_landing"] is None else CallerAskLanding.model_validate(stored["holder_landing"]),
            )
        )
    return tuple(waiters)


_EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)


def encode_deadline(deadline: datetime) -> str:
    """Encode a deadline as its whole microseconds since the epoch, a text no JSON codec rounds."""
    return str((deadline - _EPOCH) // timedelta(microseconds=1))


def encode_deadlines(deadlines: Mapping[str, datetime | None]) -> str:
    """Encode each entry id's deadline as the JSON text a barrier stores."""
    return json.dumps(
        {entry_id: None if deadline is None else encode_deadline(deadline) for entry_id, deadline in deadlines.items()}
    )


def decode_deadlines(encoded: str) -> dict[str, datetime | None]:
    """Rebuild each entry id's deadline from its stored text (:func:`encode_deadlines`'s inverse)."""
    return {
        entry_id: None if deadline is None else _EPOCH + timedelta(microseconds=int(deadline))
        for entry_id, deadline in json.loads(encoded).items()
    }


def validated_resolution(word: Any) -> Resolution:
    """``word`` as a :data:`Resolution`.

    Raises:
        ParkIndexCorruptError: ``word`` is not a resolution word.
    """
    if word not in _RESOLUTIONS:
        raise ParkIndexCorruptError(f"unknown park resolution {word!r}; expected one of {sorted(_RESOLUTIONS)}")
    return cast("Resolution", word)


@dataclass(frozen=True)
class Barrier:
    """A step barrier: the consumer's ``expected`` map, the answers buffered so far, its own fields.

    ``deadlines`` is the deadline each entry of the step stands to, ``None`` for an entry that has none. ``waiters``
    are the runs that wait for the step's end, in the order they came. ``under`` is the chain key the step's run was
    dispatched under, ``None`` for the outermost run of its tree. ``hands_on`` are the members, each a call the step
    waits for, whose questions the step's run passes to its caller. ``begun`` is when a drive of the step began,
    ``None`` where none did.
    """

    expected: dict[str, Any]
    deadlines: dict[str, datetime | None]
    outputs: dict[str, Any]
    fields: dict[str, str]
    waiters: tuple[Waiter, ...] = ()
    under: str | None = None
    hands_on: frozenset[str] = frozenset()
    begun: datetime | None = None

    def fields_read(self) -> FieldsRead:
        """Every consumer field this read of the barrier held."""
        return FieldsRead("", frozenset(self.fields))

    def open_members(self) -> list[str]:
        """The members no answer is buffered for, in order."""
        return [member for member in self.expected if member not in self.outputs]

    def latest_deadline(self) -> datetime | None:
        """The latest deadline an entry of the step stands to, or ``None`` where none has one."""
        return max((deadline for deadline in self.deadlines.values() if deadline is not None), default=None)


@dataclass(frozen=True)
class FieldsRead:
    """The consumer fields a caller read off a barrier: every name it held under ``prefix``, the empty one for all."""

    prefix: str
    names: frozenset[str]


@dataclass(frozen=True)
class ReplacedStep:
    """The step a run leaves for the one it parks on next: the lease it is driven under, its members, its value.

    ``fields_read`` is what the end depends on, as a finalize's.
    """

    lease: DriveLease
    member_ids: Sequence[str]
    value: Any
    fields_read: FieldsRead | None = None


@dataclass(frozen=True)
class StepFields:
    """Another step a park reads or writes: the consumer fields it puts onto that step's barrier, and what it waits on.

    ``must_stand``: whether the park depends on that barrier. Where it is gone, a park that depends on it writes
    nothing, and one that does not goes without these fields. A park is given at least the life a barrier it
    depends on has left when it is written.

    ``deadline_for``: the park's entry that waits for that step. Where the step stands, the entry's deadline is that
    step's latest one as the park is written, at most ``at_most``, and the entry and the park last at least as long as
    that step; where it is gone, the deadline given for the entry stands.
    """

    thread_id: str
    step: str
    fields: Mapping[str, str]
    must_stand: bool
    deadline_for: str | None = None
    at_most: datetime | None = None


@dataclass(frozen=True)
class BufferResult:
    """Progress after an answer was buffered: answered members, all members, the still-open members in order.

    ``deadlines`` is the deadline each entry of the step stood to as the answer was given, ``None`` for an entry that
    has none.
    """

    present: int
    total: int
    remaining: list[str]
    deadlines: dict[str, datetime | None]

    def latest_deadline(self, entry_ids: Iterable[str]) -> datetime | None:
        """The latest deadline among ``entry_ids``, or ``None`` where none of them has one."""
        standing = (self.deadlines[entry_id] for entry_id in entry_ids)
        return max((deadline for deadline in standing if deadline is not None), default=None)


@dataclass(frozen=True)
class ResolutionRecord:
    """What a resolved step stored: how it resolved, the value a redelivery replays, and whom its end is owed.

    ``under`` is the chain key the step's run was dispatched under: with one, ``value`` is the result of the call made
    under it; with ``None`` it is that run's own end. ``waiters`` are the step's waiters where it ended, none where its
    run parked again. ``served`` are the chain keys of those the end reached or who went on without the call.
    ``returned`` holds what the platform delivers for the step, noted once every waiter is served or, with nothing to
    deliver, once a run that waited inline took the end; ``None`` before. ``notes`` is what the driver noted on the end
    for the runs of its own that wait for it, opaque here, ``None`` for nothing.
    """

    thread_id: str
    step: str
    resolution: Resolution
    value: Any
    waiters: tuple[Waiter, ...] = ()
    served: frozenset[str] = frozenset()
    under: str | None = None
    returned: tuple[Any] | None = None
    notes: Any = None

    def unserved(self) -> tuple[Waiter, ...]:
        """The waiters the end has not reached, in order."""
        return tuple(waiter for waiter in self.waiters if waiter.chain_key not in self.served)
