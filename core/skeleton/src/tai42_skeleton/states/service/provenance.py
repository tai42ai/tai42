"""The write-provenance chokepoint.

Completes a consumer's :class:`~tai42_contract.states.WriteOrigin` into a
:class:`~tai42_contract.states.CompletedOrigin`, stamping ``door``/``actor``/``turn_id``/
``inbound_id`` from the ambient :class:`~tai42_contract.states.StateContext` the entering door
deposited, so the audit ledger is never optional or forgeable.
"""

from __future__ import annotations

from tai42_contract.doors import MissingDoorContextError
from tai42_contract.states.models import CompletedOrigin, StateContext, WriteOrigin
from tai42_kit.doors import lookup_door

from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.service.base import _StatesServiceBase


class _ProvenanceMixin(_StatesServiceBase):
    def _complete_origin(self, origin: WriteOrigin) -> CompletedOrigin:
        """Complete a consumer's :class:`WriteOrigin` into a :class:`CompletedOrigin`.

        Stamps ``door``/``actor``/``turn_id``/``inbound_id`` from the ambient context. A write
        under no context raises :class:`MissingDoorContextError` and one whose door the
        registry does not hold :class:`~tai42_contract.doors.UndeclaredDoorError`, both before
        anything is stamped: each marks a code path that bypassed its door. The consumer's
        ``door``/``actor``/``turn_id`` cannot be supplied (absent from :class:`WriteOrigin`,
        ``extra='forbid'``), so the ledger can never be forged.
        """
        ctx = current_state_context()
        if ctx is None:
            raise MissingDoorContextError("a state write")
        lookup_door(ctx.door)
        return CompletedOrigin(
            consumer=origin.consumer,
            meta=origin.meta,
            run_id=origin.run_id,
            op_id=origin.op_id,
            door=ctx.door,
            actor=ctx.actor,
            turn_id=ctx.turn_id,
            inbound_id=ctx.inbound_id,
        )

    def context(self) -> StateContext | None:
        return current_state_context()
