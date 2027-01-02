"""The ownership chokepoint's doors under ``/api/ownership``: the caller's own things, and the administrator's.

The view of everything the caller owns is every caller's own ``read``. The administrator's
existence view is an admin-only ``fenced`` read; its transfer, disable and enable are admin-only
``fenced`` mutations, each keyed by the registered kind's key and the record's name. They are routes
of the chokepoint's one door over the ownership registry, never a kind's own route, so a kind a
plugin registers has them as the platform's kinds have them.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.my_things import list_my_things as _list_my_things_op
from tai42_skeleton.operations.team_things import disable_team_thing as _disable_team_thing_op
from tai42_skeleton.operations.team_things import enable_team_thing as _enable_team_thing_op
from tai42_skeleton.operations.team_things import list_team_things as _list_team_things_op
from tai42_skeleton.operations.team_things import transfer_team_thing as _transfer_team_thing_op

#: The ownership chokepoint's door.
API_OWNERSHIP_DOOR = DoorDeclaration(
    name="api:ownership",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="members",
    owner=__name__,
)
register_door(API_OWNERSHIP_DOOR)

list_my_things = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_my_things_op),
    door=API_OWNERSHIP_DOOR.name,
    path="/api/ownership/my-things",
    method="GET",
    action="read",
    self_service=True,
)

list_team_things = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_team_things_op),
    door=API_OWNERSHIP_DOOR.name,
    path="/api/ownership/team-things",
    method="GET",
    action="fenced",
)

transfer_team_thing = register_operation_route(
    tai42_app,
    operation_metadata_of(_transfer_team_thing_op),
    door=API_OWNERSHIP_DOOR.name,
    path="/api/ownership/team-things/{kind}/{name:path}/transfer",
    method="POST",
    action="fenced",
)

disable_team_thing = register_operation_route(
    tai42_app,
    operation_metadata_of(_disable_team_thing_op),
    door=API_OWNERSHIP_DOOR.name,
    path="/api/ownership/team-things/{kind}/{name:path}/disable",
    method="POST",
    action="fenced",
)

enable_team_thing = register_operation_route(
    tai42_app,
    operation_metadata_of(_enable_team_thing_op),
    door=API_OWNERSHIP_DOOR.name,
    path="/api/ownership/team-things/{kind}/{name:path}/enable",
    method="POST",
    action="fenced",
)
