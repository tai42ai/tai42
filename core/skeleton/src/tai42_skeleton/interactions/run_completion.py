"""A parked run's per-run completion id and the deferred door binding applied at its terminal.

Every rung of the continuation delivery ladder keys on the completion id of the run that ended, and
the deferred binding apply on the run the binding names, so a redelivery of the same terminal lands
once.
"""

from __future__ import annotations

from typing import Any
from uuid import NAMESPACE_URL, uuid5

from tai42_contract.interactions import DeferredBinding

from tai42_skeleton.tools.state_binding import apply_binding_updates

__all__ = ["apply_deferred_binding", "run_completion_id"]


def run_completion_id(run_delivery_id: str) -> str:
    """The per-run delivery id every ladder rung keys on — a uuid5 over the run's delivery identity.

    The id names the run whose end is delivered, which keeps it for life, whatever run the question that
    reached the end is stored under. One run has one end, so every redelivery of it resolves to the SAME
    id: an address fire dedupes, a waiting outcome writes once. Two runs of one tree that end apart have
    two, and both ends are delivered.
    """
    return str(uuid5(NAMESPACE_URL, f"tai42:park-delivery:{run_delivery_id}"))


async def apply_deferred_binding(deferred: DeferredBinding | None, output: Any) -> None:
    """Apply a parked run's DEFERRED door binding UPDATES at its real terminal, once per run.

    The door that STARTED the run dropped its binding updates on the park (a pause is not a clean
    output); they are applied HERE, over the run's real terminal ``output``, exactly as the live
    dispatch would have. The updates are recorded as one set under the run the binding names, so an
    at-least-once redelivery re-driving the same terminal writes none of them, and neither does the end
    of a question that run left open when it ended at its door: the door has closed the set. The binding
    around it applies after it, as a set of its own. ``None``, a run that carried no binding, is a no-op.
    """
    if deferred is None:
        return
    # The concrete process app the binding runtime applies through (``app.states``/``app.storage``).
    # Function-local: a module-level edge into the app singleton would couple the detached-fire
    # module to the whole server build at import.
    from tai42_skeleton.app.instance import build_app

    await apply_binding_updates(
        build_app(),
        deferred.attaches,
        dict(deferred.run_input),
        output,
        deferred.door_id,
        idempotency_scope=deferred.update_set,
    )
    await apply_deferred_binding(deferred.around, output)
