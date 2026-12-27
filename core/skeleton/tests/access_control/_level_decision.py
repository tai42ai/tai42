"""The per-tag level decision on a request target, over the registered route the target resolves to."""

from __future__ import annotations

from tai42_contract.access_control.models import AccessPolicy

from tai42_skeleton.access_control.role_gate import DenialCause, resolve_route_meta
from tai42_skeleton.access_control.role_grants import role_level_decision_for_route


async def level_decision(
    policy: AccessPolicy, owner_policy: AccessPolicy | None, path: str, method: str, version: int
) -> tuple[bool, DenialCause | None]:
    """The level decision on ``method path``, which must name a registered route."""
    route = resolve_route_meta(path, method)
    assert route is not None, f"{method} {path} resolves to no registered route"
    return await role_level_decision_for_route(policy, owner_policy, route, method, version)
