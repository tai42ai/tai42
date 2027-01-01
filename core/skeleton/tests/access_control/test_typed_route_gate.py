"""A route is gated by its level and its fence whatever type its path parameter declares.

An ordinary parameter stands beside each typed one: the gate, the capability projection and the boot
audit treat the two alike.
"""

from __future__ import annotations

import re

import pytest
from starlette.convertors import CONVERTOR_TYPES, StringConvertor
from tests._route_generations import ProbeRoute, record_route

from tai42_skeleton.access_control import role_gate
from tai42_skeleton.access_control.backend import AuthorizationError
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.role_gate import DenialCause
from tai42_skeleton.access_control.role_surface import EDITOR_JQ
from tai42_skeleton.access_control.startup import check_fenced_routes_resolvable
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.route_action import RouteAction

from ._auth_backend import authenticate_and_decide, http_connection

pytestmark = pytest.mark.usefixtures("route_registry_restored")

_UUID = "9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
_PARAMETERS = [
    pytest.param("{name}", "seven", id="ordinary"),
    pytest.param("{name:int}", "7", id="int"),
    pytest.param("{name:float}", "7.5", id="float"),
    pytest.param("{name:uuid}", _UUID, id="uuid"),
    pytest.param("{name:path}", "a/b", id="path"),
]
_GATED: list[tuple[RouteAction, DenialCause]] = [
    ("write", DenialCause.LEVEL_MISS),
    ("fenced", DenialCause.HARD_FENCE),
]


@pytest.fixture
async def probe_reader_backend(role_holders_auth_backend, seeded_role_store, pg):
    """The auth backend with ``ed`` holding a role that reads the probe's feature and writes nothing."""
    role = {
        "name": "probe-reader",
        "description": "",
        "scopes": ["*"],
        "base_tier": "editor",
        "grants": {"probe": "read"},
        "condition": {"content": EDITOR_JQ},
        "allow_all": False,
    }
    await seeded_role_store.create("role", role["name"], role)
    pg.policy("ed")["policy_data"] = {ROLE_POINTER_KEY: role["name"]}
    return role_holders_auth_backend


@pytest.mark.parametrize(("action", "cause"), _GATED, ids=["level", "fence"])
@pytest.mark.parametrize(("parameter", "value"), _PARAMETERS)
async def test_a_role_below_the_level_of_a_route_is_refused(
    probe_reader_backend, parameter: str, value: str, action: RouteAction, cause: DenialCause
) -> None:
    template = f"/api/probe/{parameter}"
    record_route(route_registry, ProbeRoute(template, methods=("POST",), tags=("probe",), action=action))
    resolved = role_gate.resolve_route_meta(f"/api/probe/{value}", "POST")
    assert resolved is not None
    assert resolved.path == template
    with pytest.raises(AuthorizationError) as denied:
        await authenticate_and_decide(
            probe_reader_backend,
            http_connection({"Authorization": "Bearer ed"}, path=f"/api/probe/{value}", method="POST"),
        )
    assert denied.value.cause is cause


@pytest.mark.parametrize("parameter", ["{name:int}", "{name:float}", "{name:uuid}"])
def test_a_value_a_typed_parameter_does_not_admit_is_the_next_routes(parameter: str) -> None:
    record_route(route_registry, ProbeRoute(f"/api/probe/{parameter}", action="fenced"))
    record_route(route_registry, ProbeRoute("/api/probe/{name}"))
    resolved = role_gate.resolve_route_meta("/api/probe/seven", "GET")
    assert resolved is not None
    assert resolved.path == "/api/probe/{name}"


def test_a_path_parameter_the_router_matches_empty_resolves_to_its_route() -> None:
    record_route(route_registry, ProbeRoute("/api/probe/{name:path}", action="fenced"))
    resolved = role_gate.resolve_route_meta("/api/probe/", "GET")
    assert resolved is not None
    assert resolved.path == "/api/probe/{name:path}"


@pytest.mark.parametrize("parameter", ["{name}", "{name:int}", "{name:float}", "{name:uuid}", "{name:path}"])
async def test_a_fenced_route_passes_the_boot_audit_unless_another_answers_for_it(parameter: str) -> None:
    route_registry.reset_generation()
    record_route(route_registry, ProbeRoute(f"/api/probe/{parameter}", action="fenced"))
    await check_fenced_routes_resolvable()

    route_registry.reset_generation()
    record_route(route_registry, ProbeRoute("/api/{rest:path}"))
    record_route(route_registry, ProbeRoute(f"/api/probe/{parameter}", action="fenced"))
    with pytest.raises(RuntimeError, match="fail open"):
        await check_fenced_routes_resolvable()


async def test_a_fenced_route_no_sample_path_can_be_made_for_fails_the_boot_audit(monkeypatch) -> None:
    class _LooksAhead(StringConvertor):
        regex = "(?=a)[^/]+"

    monkeypatch.setitem(CONVERTOR_TYPES, "ahead", _LooksAhead())
    route_registry.reset_generation()
    record_route(route_registry, ProbeRoute("/api/probe/{name:ahead}", action="fenced"))
    with pytest.raises(RuntimeError, match=re.escape("GET /api/probe/{name:ahead}")):
        await check_fenced_routes_resolvable()
