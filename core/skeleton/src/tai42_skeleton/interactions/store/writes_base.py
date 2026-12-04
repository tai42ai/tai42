"""Addressing and subject-index write primitives shared by the question-lifecycle mutations.

The open-slot index selector, the denormalized ``to`` reader, and the subject-parks and run-parks
leave enqueuers that the add, answer, prune and kill mutations all write through.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable
from typing import Any, Literal, cast

from . import records, serde
from .address import ADDRESS_FIELDS, AskAddress
from .keys import _StoreKeys

# Which door a park's answer/outcome is addressed to. ``"user"`` asks reserve from
# ``open_key`` under ``max_concurrent``; ``"caller"`` asks (and the waiting outcomes
# they leave) reserve from ``open_caller_key`` under ``max_concurrent_caller``. The two
# caps are independent. Denormalized onto the state hash (absent means ``"user"``) so a
# terminal claim / prune frees the RIGHT index member from a single ``hget``.
AskTo = Literal["user", "caller"]


class _StoreWritesBase(_StoreKeys):
    """The addressing and subject-leave write helpers shared by every question-lifecycle mutation."""

    def _open_key_for(self, to: AskTo) -> str:
        """The open-slot ZSET a ``to``-addressed entry reserves from — the two caps are independent."""
        return self.open_caller_key if to == "caller" else self.open_key

    @staticmethod
    async def _read_address(pipe: Any, state_key: str) -> AskAddress:
        """Read the ask's denormalized address off its state hash, in one HMGET (pre-MULTI phase)."""
        values = await cast("Awaitable[list[str | bytes | None]]", pipe.hmget(state_key, ADDRESS_FIELDS))
        return AskAddress.of_fields(
            {name: serde.as_str(value) for name, value in zip(ADDRESS_FIELDS, values, strict=True)}
        )

    @staticmethod
    def _addressed_to(value: str | None) -> AskTo:
        """Read the denormalized ``to`` field: ``"caller"`` only when explicitly stamped, else ``"user"``."""
        return "caller" if value == "caller" else "user"

    def _queue_run_leave(self, pipe: Any, run_delivery_id: str | None, member: str) -> None:
        """Enqueue the ``SREM`` of ``member`` from its run's park index (nothing for a run-less park)."""
        if run_delivery_id is not None:
            pipe.srem(self.run_parks_key(run_delivery_id), member)

    def _queue_subject_leave(self, pipe: Any, subjects: str | None, member: str) -> None:
        """Enqueue the ``SREM`` of ``member`` from every subject-parks set the descriptor addresses."""
        if subjects is None:
            return
        for target_kind, target_name, kind, key in records.iter_subject_keys(json.loads(subjects)):
            pipe.srem(self.subject_parks_key(target_kind, target_name, kind, key), member)
