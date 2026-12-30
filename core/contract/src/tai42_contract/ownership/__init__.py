"""The ownership rule: the fields every added record embeds, the acts asked of it, a kind's registration."""

from __future__ import annotations

from tai42_contract.ownership.acts import SHAREE_ACTS, OwnershipAct, sharing_act
from tai42_contract.ownership.errors import (
    HeldNameGoneError,
    KeySharesWithEveryoneError,
    MemberSharesWithEveryoneError,
    OwnerEndedError,
    OwnerUnboundError,
    RecordDisabledError,
    RecordOutOfReachError,
    UnknownShareeError,
    no_owner_message,
)
from tai42_contract.ownership.kinds import SHARED_CONNECTION_KIND_KEY, KindNoun, OwnedKind, OwnershipLevel
from tai42_contract.ownership.record import EVERYONE, OwnedRecord, PrincipalId, created_ownership
from tai42_contract.ownership.record_frame import RecordFrame
from tai42_contract.ownership.registration import (
    ExistenceQuery,
    LockRecords,
    OwnedKindRegistration,
    OwnedRecordRow,
    OwnerRewrite,
    RemovedRecords,
    existence_listed,
)
from tai42_contract.ownership.upsert_decision import UpsertDecision

__all__ = [
    "EVERYONE",
    "SHARED_CONNECTION_KIND_KEY",
    "SHAREE_ACTS",
    "ExistenceQuery",
    "HeldNameGoneError",
    "KeySharesWithEveryoneError",
    "KindNoun",
    "LockRecords",
    "MemberSharesWithEveryoneError",
    "OwnedKind",
    "OwnedKindRegistration",
    "OwnedRecord",
    "OwnedRecordRow",
    "OwnerEndedError",
    "OwnerRewrite",
    "OwnerUnboundError",
    "OwnershipAct",
    "OwnershipLevel",
    "PrincipalId",
    "RecordDisabledError",
    "RecordFrame",
    "RecordOutOfReachError",
    "RemovedRecords",
    "UnknownShareeError",
    "UpsertDecision",
    "created_ownership",
    "existence_listed",
    "no_owner_message",
    "sharing_act",
]
