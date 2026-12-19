"""The value types, errors and value codec of the park index (:mod:`tai42_kit.interactions.park_index`)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Final, Literal, cast, get_args

from pydantic import BaseModel
from tai42_contract.agent import RecursionLimitFinal, StructuredOutputUnresolvedFinal
from tai42_contract.interactions import ChainedResume, ResumeBuffered, RunFailed, SuspendedInteraction

# What a resolved step's record says it resolved as: ``terminal`` (the run ended), ``suspended`` (the run parked again),
# ``aborted`` (torn down by an abort or a kill).
Resolution = Literal["terminal", "suspended", "aborted"]
_RESOLUTIONS: Final[frozenset[str]] = frozenset(get_args(Resolution))


class ParkIndexError(RuntimeError):
    """Base of every park index failure."""


class DriveInProgressError(ParkIndexError):
    """Another worker holds the step's drive lease.

    Raised (never a benign return) so the platform keeps the caller's durable retry ticket and
    redelivers until the live drive completes or its lease expires.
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


class BarrierNotFoundError(ParkIndexError):
    """The step barrier an answer converges on is gone (expired or never written)."""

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
    "run_failed": RunFailed,
    "recursion_limit_final": RecursionLimitFinal,
    "structured_output_unresolved_final": StructuredOutputUnresolvedFinal,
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
    for tag, model in _CONTRACT_TYPES.items():
        if type(value) is model:
            return {_TAG_KEY: tag, "data": value.model_dump(mode="json")}
    if isinstance(value, BaseModel):
        raise ParkValueCodecError(
            f"park index values are JSON values or contract types; got {type(value).__qualname__}"
        )
    try:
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


def encode_chain(chain: ChainedResume | None) -> dict[str, Any] | None:
    """Encode the chain a step's end is owed along as a JSON mapping."""
    if chain is None:
        return None
    return {"delivery_tool": chain.delivery_tool, "chain_key": chain.chain_key, "asked_by": list(chain.asked_by)}


def decode_chain(encoded: Any) -> ChainedResume | None:
    """Rebuild a chain from its mapping (:func:`encode_chain`'s inverse).

    Raises:
        ParkIndexCorruptError: The mapping lacks a member of the chain.
    """
    if encoded is None:
        return None
    if not isinstance(encoded, dict) or not {"delivery_tool", "chain_key", "asked_by"} <= encoded.keys():
        raise ParkIndexCorruptError(f"resolution record holds a malformed chain {encoded!r}")
    return ChainedResume(encoded["delivery_tool"], encoded["chain_key"], tuple(encoded["asked_by"]))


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
    """A step barrier: the consumer's ``expected`` map, the answers buffered so far, its own fields."""

    expected: dict[str, Any]
    outputs: dict[str, Any]
    fields: dict[str, str]


@dataclass(frozen=True)
class BufferResult:
    """Progress after an answer was buffered: answered members, all members, the still-open members in order."""

    present: int
    total: int
    remaining: list[str]


@dataclass(frozen=True)
class ResolutionRecord:
    """What a resolved step stored: how it resolved, the value a redelivery replays, the chain it is fired along.

    ``chain`` is ``None`` where the step's end is owed along no chain.
    """

    resolution: Resolution
    value: Any
    chain: ChainedResume | None = None
