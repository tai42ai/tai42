"""The access-control route index is of the committed generation and follows every record and commit.

A served boot builds the index during its startup audits, then mounts the MCP transports and
the sub-MCP router, recording them in the registry. The index must reflect those records the
moment they exist: a mounted surface missing from it resolves to nothing, so an
unauthenticated request to an MCP endpoint is refused 403 instead of 401, and a GET under the
sub-MCP mount falls through to the public Studio-shell tier.
"""

from __future__ import annotations

from collections.abc import Iterator
from importlib import import_module

import pytest
from tests._route_door import TEST_ROUTES_DOOR
from tests._route_generations import ProbeRoute, commit_generation, stage_generation

from tai42_skeleton.access_control import role_gate
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.route_action import MOUNT_METHODS


@pytest.fixture(autouse=True)
def _registry_copy(route_registry_restored: None) -> Iterator[None]:
    role_gate.reset_route_index()
    yield
    role_gate.reset_route_index()


def _resolved_path(meta: RouteMetadata | None) -> str | None:
    return meta.path if meta is not None else None


def test_a_mount_recorded_after_the_index_was_built_resolves_as_a_served_surface() -> None:
    # The startup audits build the index first; the path is then only the public shell's.
    before = role_gate.resolve_served_surface("/probe-xport/svc/sse", "GET")
    assert before is None or before.public
    route_registry.record_mounted(
        path="/probe-xport/{path:path}",
        methods=MOUNT_METHODS,
        name="probe_mount",
        summary="probe mount",
        ahead_of_handlers=False,
        door=TEST_ROUTES_DOOR.name,
    )
    served = role_gate.resolve_served_surface("/probe-xport/svc/sse", "GET")
    assert served is not None
    assert served.mounted
    assert served.name == "probe_mount"


def test_a_transport_recorded_after_the_index_was_built_resolves_as_a_served_surface() -> None:
    assert role_gate.resolve_served_surface("/probe-endpoint", "POST") is None
    route_registry.record_mounted(
        path="/probe-endpoint",
        methods=["GET", "POST", "DELETE"],
        name="probe_transport",
        summary="probe",
        ahead_of_handlers=True,
        door=TEST_ROUTES_DOOR.name,
    )
    served = role_gate.resolve_served_surface("/probe-endpoint", "POST")
    assert served is not None
    assert served.name == "probe_transport"


def test_a_route_resolves_while_its_generation_is_committed_and_not_after_a_commit_without_it() -> None:
    probe = ProbeRoute("/probe-status")
    commit_generation(route_registry, probe)
    assert _resolved_path(role_gate.resolve_route_meta("/probe-status", "GET")) == "/probe-status"
    assert _resolved_path(role_gate.resolve_served_surface("/probe-status", "GET")) == "/probe-status"

    commit_generation(route_registry)

    assert any(meta.path == "/probe-status" for meta in route_registry.routes())
    assert role_gate.resolve_route_meta("/probe-status", "GET") is None
    assert role_gate.resolve_served_surface("/probe-status", "GET") is None


def test_a_route_of_a_staged_uncommitted_generation_does_not_resolve_on_the_request_path() -> None:
    commit_generation(route_registry)
    stage_generation(route_registry, ProbeRoute("/probe-staged"))
    try:
        assert role_gate.resolve_route_meta("/probe-staged", "GET") is None
        assert role_gate.resolve_served_surface("/probe-staged", "GET") is None
        building = role_gate.RouteIndex(route_registry.pending_routes(), route_registry)
        assert _resolved_path(building.resolve_handler("/probe-staged", "GET")) == "/probe-staged"
    finally:
        route_registry.abort_staging()


def test_an_unrouted_control_plane_get_resolves_to_no_route_with_the_studio_catch_all_served() -> None:
    import_module("tai42_skeleton.routers.plugins")  # the Studio catch-all
    from tai42_skeleton.middleware.audit_log import UNMATCHED_ROUTE

    catch_all = next(meta.path for meta in route_registry.live_routes() if meta.public and meta.path.startswith("/{"))
    route_registry.mark_control_plane_excluded(catch_all)

    assert role_gate.resolve_route_meta("/api/probe-unrouted", "GET") is None
    assert role_gate.resolve_served_surface("/api/probe-unrouted", "GET") is None
    assert role_gate.refusal_route("/api/probe-unrouted", "GET") == UNMATCHED_ROUTE
    # Outside the control plane the catch-all still serves the path.
    assert _resolved_path(role_gate.resolve_route_meta("/probe-page", "GET")) == catch_all
