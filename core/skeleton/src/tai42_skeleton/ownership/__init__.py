"""The ownership registry, the one ownership check, and the owned write's owner-standing read."""

from __future__ import annotations

from tai42_skeleton.ownership.check import acts_as_every_owner, check_act, records_in_reach, records_permitting
from tai42_skeleton.ownership.registry import OwnershipRegistry
from tai42_skeleton.ownership.standing import creating_owner, owned_create, owned_write, owned_writes

__all__ = [
    "OwnershipRegistry",
    "acts_as_every_owner",
    "check_act",
    "creating_owner",
    "owned_create",
    "owned_write",
    "owned_writes",
    "records_in_reach",
    "records_permitting",
]
