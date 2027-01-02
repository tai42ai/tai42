"""The door registry's door: ``GET /api/doors``, reached by any authenticated identity.

A thin adapter over ``list_doors``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.doors import list_doors as _list_doors_op

#: The door registry's family door.
API_DOORS_DOOR = DoorDeclaration(
    name="api:doors",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="doors",
    owner=__name__,
)
register_door(API_DOORS_DOOR)

list_doors = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_doors_op),
    door=API_DOORS_DOOR.name,
    path="/api/doors",
    method="GET",
    action="read",
    self_service=True,
    any_authenticated=True,
)
