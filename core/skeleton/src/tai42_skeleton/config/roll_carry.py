"""The fleet recycle roll a bounded change handed to this bus member, carried out here.

The member carries the roll out as its own tracked task, outside every bound: it waits each
target's drain plus the step, and, when the roll converged and the writer needs its own restart,
departs itself last.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from tai42_skeleton.config.recycle_policy import recycle_decision
from tai42_skeleton.config.recycle_roll import Orchestrate, roll_decided

if TYPE_CHECKING:
    from tai42_skeleton.app.bus.ops import CarryRoll
    from tai42_skeleton.app.bus.worker_bus import WorkerBus
    from tai42_skeleton.app.writer_exit import WriterExitScope

logger = logging.getLogger("tai42_skeleton.config.roll_handoff")


async def carry_handed_off_roll(
    bus: WorkerBus, op: CarryRoll, exits: WriterExitScope, *, orchestrate: Orchestrate
) -> None:
    """Carry out the roll ``op`` hands this member, holding its exit in ``exits``, and depart last when owed.

    The decision is made again from the op's inputs and the roll runs as the change's own would
    (:func:`~tai42_skeleton.config.recycle_roll.roll_decided`), owing the writer's exit into
    ``exits``, which holds this member's exit from the op's answer on, so a recycle op from
    another worker's roll leaves the member to this roll. Settling ``exits`` once the roll ended
    departs the member when the converged roll owes its restart, else releases the hold. A roll
    that stopped is logged at ERROR by the roll and departs nothing; one cancelled (the worker's
    shutdown) is logged at ERROR naming the change and re-raised.
    """
    decision = recycle_decision(
        op.report, op.pinned, op.writer, addressed=set(op.addressed) if op.addressed is not None else None
    )
    logger.info("carrying the fleet recycle for %s handed to this worker", op.change)
    try:
        await roll_decided(
            bus,
            op.report,
            decision,
            op.pinned,
            change=op.change,
            orchestrate=orchestrate,
            writer_exits=op.writer_exits,
            exits=exits,
        )
    except asyncio.CancelledError:
        logger.exception(
            "the fleet recycle for %s handed to this worker was cancelled mid-roll (the worker is stopping) — "
            "the targets it had not reached keep their state",
            op.change,
        )
        raise
    await exits.settle()
