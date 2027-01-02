"""HTTP surface for checkpoint retention — one thin adapter over the operation.

``POST /api/checkpoints/sweep`` runs ``sweep_checkpoints``. It is a deployment-wide
destructive memory purge, so it is ``action="fenced"`` — admin only.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.checkpoints import sweep_checkpoints as _sweep_checkpoints_op
from tai42_skeleton.operations.decorator import operation_metadata_of

#: The checkpoints family's door.
API_CHECKPOINTS_DOOR = DoorDeclaration(
    name="api:checkpoints",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_CHECKPOINTS_DOOR)

sweep_checkpoints = register_operation_route(
    tai42_app,
    operation_metadata_of(_sweep_checkpoints_op),
    door=API_CHECKPOINTS_DOOR.name,
    path="/api/checkpoints/sweep",
    method="POST",
    action="fenced",
)
