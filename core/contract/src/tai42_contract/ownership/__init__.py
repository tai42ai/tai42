"""The ownership rule: the fields every added record embeds, the acts asked of it, a kind's registration."""

from __future__ import annotations

from tai42_contract.ownership.acts import SHAREE_ACTS, OwnershipAct, sharing_act
from tai42_contract.ownership.errors import (
    OwnerEndedError,
    OwnerUnboundError,
    RecordDisabledError,
    RecordOutOfReachError,
    no_owner_message,
)
from tai42_contract.ownership.kinds import SHARED_CONNECTION_KIND_KEY, KindNoun, OwnedKind, OwnershipLevel
from tai42_contract.ownership.record import EVERYONE, OwnedRecord, PrincipalId, created_ownership
from tai42_contract.ownership.registration import (
    ExistenceQuery,
    OwnedKindRegistration,
    OwnedRecordRow,
    OwnerRewrite,
    existence_listed,
)
from tai42_contract.ownership.upsert_decision import UpsertDecision

__all__ = [
    "EVERYONE",
    "SHARED_CONNECTION_KIND_KEY",
    "SHAREE_ACTS",
    "ExistenceQuery",
    "KindNoun",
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
    "RecordOutOfReachError",
    "UpsertDecision",
    "created_ownership",
    "existence_listed",
    "no_owner_message",
    "sharing_act",
]
