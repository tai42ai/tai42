"""The retire's drain floor: how long retiring a serving generation may legally spend draining real work."""

from __future__ import annotations

from typing import Final

# The drains of real work a retire runs in sequence, each bounded by the drain budget.
RETIRE_DRAIN_STEPS: Final = 3


def retire_drain_floor_seconds(budget: float) -> float:
    """The longest a retire may legally spend draining real work, for the drain budget ``budget``.

    The retire drains the generation's admitted work, then its supervisors' terminal
    writes, then its retired client pools' leases, in sequence, each bounded by the one drain
    budget — so a retire whose work all finishes legally may spend three budgets. The
    periodic-loop cancels that precede the drains are bounded as a guard against a wedged loop
    (an overrun is logged as abandoning it) and are not drain.
    """
    return RETIRE_DRAIN_STEPS * budget
