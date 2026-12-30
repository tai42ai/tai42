"""The hand-over to a tool on a fake interactions facade: the fake's own ``visit`` driven with what the fire carries."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from tai42_contract.interactions import ToolHandOver, VisitOutcome


async def visit_handed_over(visit: Callable[..., Awaitable[VisitOutcome]], fire: ToolHandOver) -> VisitOutcome:
    """Drive ``visit`` with ``fire``'s request, as the real hand-over drives the shared visit.

    ``on_act`` reaches ``visit`` only where the fire carries one, so a fake ``visit`` that takes none still serves.
    """
    request: dict[str, Any] = {
        "target_name": fire.target_name,
        "cancel": fire.cancel,
        "resume": fire.resume,
        "start": fire.start,
        "extras": fire.extras,
        "state_binding": fire.state_binding,
        "binding_owner": fire.binding_owner,
        "receives_outcome": fire.receives_outcome,
    }
    if fire.on_act is not None:
        request["on_act"] = fire.on_act
    return await visit(**request)
