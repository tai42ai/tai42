"""What a turn's visit did with the route's target, heard from the visit's ``on_act`` notices."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_contract.interactions import VisitAct

    from tai42_skeleton.conversations.models import TargetAction


class _VisitActs:
    """The target action of one visit: ``"none"`` until the visit starts the target or commits a claim.

    A start is heard on its ``before`` notice, the start being awaited right after it. A resume or a
    take is heard only on its ``committed`` notice: a claim whose ``before`` fired may still lose its
    race. A cancel acts on parked entries, never on the target.
    """

    def __init__(self) -> None:
        self.action: TargetAction = "none"

    async def notice(self, act: VisitAct) -> None:
        """Record ``act`` when it is the visit starting the target or committing a claim."""
        if act.action == "start":
            self.action = "started"
        elif act.phase == "committed" and act.action == "resume":
            self.action = "resumed"
        elif act.phase == "committed" and act.action == "take":
            self.action = "taken"
