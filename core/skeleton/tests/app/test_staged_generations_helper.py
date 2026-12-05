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
from tai42_skeleton.app.route_registry import RouteOwner, RouteRegistry
from tai42_skeleton.app.serving_core import record_streamable_http_surface

from .._fakes.no_identity_provider import NoIdentityProvider
from .._staged_generations import (
    _snapshot,
    preserved_staged_generations,
    saved_objects,
    staged_participants,
    staged_primitives_of,
)


def test_participants_are_every_global_the_staging_phases_reference() -> None:
    participants = staged_participants()
    # The route registry's shape index is staged under its own method names, so it is
    # found by reference from the staging phases rather than by a shared method name.
    assert participants["route_registry"] is registry_staging.route_registry
    assert len(participants) >= 2


def test_a_registry_wrapping_a_staged_generation_yields_both_primitives() -> None:
    primitives = staged_primitives_of(identity_registry)
    assert any(isinstance(p, NamedFactoryRegistry) for p in primitives)
    assert any(isinstance(p, StagedGeneration) for p in primitives)


async def _handler(request: Request) -> Response:
    return JSONResponse({"data": {}})


def test_an_empty_committed_generation_is_restored_after_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = RouteRegistry()
    monkeypatch.setattr(registry_staging, "route_registry", registry)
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
    monkeypatch.setattr(registry_staging, "route_registry", (registry_staging.route_registry,))
    with pytest.raises(TypeError, match=r"registry_staging\.route_registry \(tuple\)"):
        staged_participants()


class _NoStagedState:
    def __init__(self) -> None:
        self.entries: dict[str, object] = {}

    def begin_shape_staging(self) -> None: ...

    def commit_shape_staging(self) -> None: ...

    def abort_shape_staging(self) -> None: ...


def test_a_referenced_global_reaching_no_staged_primitive_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry_staging, "route_registry", _NoStagedState())
    with pytest.raises(TypeError, match=r"registry_staging\.route_registry \(_NoStagedState\) .* no staged-registry"):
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
