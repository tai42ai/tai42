"""The test helper that preserves every per-generation global across an epoch build."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_kit.access_control import registry as identity_registry
from tai42_kit.registry import NamedFactoryRegistry, StagedGeneration
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app import registry_staging
from tai42_skeleton.app.mcp_endpoints import mcp_endpoint_for
from tai42_skeleton.app.route_registry.metadata import RouteOwner
from tai42_skeleton.app.route_registry.registry import RouteRegistry, route_registry
from tai42_skeleton.app.serving_core import record_streamable_http_surface

from .. import _staged_generations
from .._fakes.no_identity_provider import NoIdentityProvider
from .._staged_generations import (
    _snapshot,
    preserved_staged_generations,
    saved_objects,
    stage_in_place_of_the_route_registry,
    staged_participants,
    staged_primitives_of,
)


def test_participants_are_every_global_the_staging_phases_reference() -> None:
    participants = list(staged_participants().values())
    assert participants == list(registry_staging._STAGED_GLOBALS)
    assert route_registry in participants


def test_a_global_a_phase_references_beside_the_others_is_a_participant(monkeypatch: pytest.MonkeyPatch) -> None:
    def commit_staging_all() -> None:
        registry_staging.route_registry.commit_staging()

    monkeypatch.setattr(_staged_generations, "_STAGING_PHASES", (commit_staging_all,))
    assert staged_participants() == {"route_registry": route_registry}


def test_a_registry_wrapping_a_staged_generation_yields_both_primitives() -> None:
    primitives = staged_primitives_of(identity_registry)
    assert any(isinstance(p, NamedFactoryRegistry) for p in primitives)
    assert any(isinstance(p, StagedGeneration) for p in primitives)


async def _handler(request: Request) -> Response:
    return JSONResponse({"data": {}})


def test_an_empty_committed_generation_is_restored_after_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = RouteRegistry()
    stage_in_place_of_the_route_registry(monkeypatch, registry)
    registry.record(
        path="/api/acme/one/ping",
        methods=["POST"],
        name=None,
        handler=_handler,
        summary="s",
        tags=["t"],
        authed=False,
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        owner=RouteOwner(kind="plugin", owner_ref="acme/one", item_name="web"),
        public=True,
        door=TEST_ROUTES_DOOR.name,
    )
    before = [(obj, _snapshot(obj)) for obj in saved_objects()]
    assert registry.match("/api/acme/one/ping", "POST") is not None

    with preserved_staged_generations():
        registry_staging.begin_staging_all()
        registry_staging.commit_staging_all()
        assert registry.match("/api/acme/one/ping", "POST") is None

    assert registry.match("/api/acme/one/ping", "POST") is not None
    after = [(obj, _snapshot(obj)) for obj in saved_objects()]
    assert after == before


def test_a_committed_identity_provider_is_restored_after_the_block() -> None:
    identity_registry.register_identity_provider("acme", NoIdentityProvider)
    held = identity_registry.iter_identity_provider_names_staged()

    with preserved_staged_generations():
        registry_staging.begin_staging_all()
        registry_staging.commit_staging_all()
        assert identity_registry.iter_identity_provider_names_staged() == []

    assert identity_registry.iter_identity_provider_names_staged() == held
    assert identity_registry.get_identity_provider_factory("acme") is NoIdentityProvider


def test_a_referenced_global_without_attribute_state_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    stage_in_place_of_the_route_registry(monkeypatch, (route_registry,))
    with pytest.raises(TypeError, match=r"registry_staging\.\S+ \(tuple\)"):
        staged_participants()


class _NoStagedState:
    def __init__(self) -> None:
        self.entries: dict[str, object] = {}

    def begin_staging(self) -> None: ...

    def commit_staging(self) -> None: ...

    def abort_staging(self) -> None: ...


def test_a_referenced_global_reaching_no_staged_primitive_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    stage_in_place_of_the_route_registry(monkeypatch, _NoStagedState())
    with pytest.raises(TypeError, match=r"registry_staging\.\S+ \(_NoStagedState\) .* no staged-registry"):
        staged_participants()


def test_a_table_memoised_on_the_route_registry_version_is_not_served_after_the_block() -> None:
    # The MCP endpoint map is memoised on the route registry version. Both blocks record as
    # many routes, and nothing reads the map between them, so the second block reaches the
    # version the first block's table carries unless the restore moves the version on.
    with preserved_staged_generations():
        record_streamable_http_surface("/first-block", stateless=False)
        assert mcp_endpoint_for("/first-block") == "/first-block"
    with preserved_staged_generations():
        record_streamable_http_surface("/second-block", stateless=False)
        assert mcp_endpoint_for("/second-block") == "/second-block"
