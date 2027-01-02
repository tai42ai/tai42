"""A router module carrying the probe operations the execution-seam matrix drives end to end,
one per authorization CLASS and one more.

``exec_probe_fenced`` sits at a ``fenced`` route (admin-only, enforced by the per-tag LEVEL
pass alone); ``exec_probe_read`` at a grantable ``read`` route decided by the caller's
scope; ``exec_probe_item`` at a grantable ``read`` route holding a path parameter. Real
fenced operations either mutate the process or are blocked from projection, so these echo
instead, letting the ALLOW half of each pair assert a real result. The path parameter of
the fenced and the item probe is what a concrete resource path is synthesized from.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation, operation_metadata_of

# Every probe body that actually RAN, in order. Reset by each boot, since the router
# module is re-imported on every start.
register_door(TEST_ROUTES_DOOR)


calls: list[tuple[str, str]] = []


@operation(
    summary="Echo a mark through a fenced route",
    tags=["tools"],
    no_body_reason="test fixture: response body not under test",
)
async def exec_probe_fenced(target: str, mark: str = "") -> str:
    """Echo ``target``/``mark``; reached only on an allow."""
    calls.append(("fenced", mark))
    return f"fenced:{target}:{mark}"


@operation(
    summary="Echo a mark through a grantable read route",
    tags=["tools"],
    no_body_reason="test fixture: response body not under test",
)
async def exec_probe_read(mark: str = "") -> str:
    """Echo ``mark``; reached only on an allow."""
    calls.append(("read", mark))
    return f"read:{mark}"


@operation(
    summary="Echo a mark through a grantable read route naming a target",
    tags=["tools"],
    no_body_reason="test fixture: response body not under test",
)
async def exec_probe_item(target: str, mark: str = "") -> str:
    """Echo ``target``/``mark``; reached only on an allow."""
    calls.append(("item", mark))
    return f"item:{target}:{mark}"


register_operation_route(
    tai42_app,
    operation_metadata_of(exec_probe_fenced),
    path="/api/exec-probe/{target}/fenced",
    method="POST",
    action="fenced",
    door=TEST_ROUTES_DOOR.name,
)

register_operation_route(
    tai42_app,
    operation_metadata_of(exec_probe_read),
    path="/api/exec-probe/read",
    method="GET",
    action="read",
    door=TEST_ROUTES_DOOR.name,
)

register_operation_route(
    tai42_app,
    operation_metadata_of(exec_probe_item),
    path="/api/exec-probe/{target}/item",
    method="GET",
    action="read",
    door=TEST_ROUTES_DOOR.name,
)
