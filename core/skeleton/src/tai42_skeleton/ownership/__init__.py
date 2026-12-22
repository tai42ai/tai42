"""The ownership registry, the one ownership check, the owned write's owner-standing read and the owner's write."""

from __future__ import annotations

from tai42_skeleton.ownership.check import (
    acting_owns,
    acts_as_every_owner,
    check_act,
    check_acts,
    check_principal_act,
    records_in_reach,
    records_permitting,
)
from tai42_skeleton.ownership.owner_write import owners_upsert, owners_write
from tai42_skeleton.ownership.registry import OwnershipRegistry
from tai42_skeleton.ownership.standing import acting_owner, creating_owner, owned_create, owned_writes

__all__ = [
    "OwnershipRegistry",
    "acting_owner",
    "acting_owns",
    "acts_as_every_owner",
    "check_act",
    "check_acts",
    "check_principal_act",
    "creating_owner",
    "owned_create",
    "owned_writes",
    "owners_upsert",
    "owners_write",
    "records_in_reach",
    "records_permitting",
]
