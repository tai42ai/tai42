"""What an operation says of itself: its docstring, then its shared notes, the same on its route and on its tool."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.manifest import ApiToolsConfig

from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.scan import _SpecApp as SpecApp
from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.backend import fleet_reload_config
from tai42_skeleton.operations.config import reload_config, write_env
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.manifest.secret_env import set_mcp_secret_env
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.operations.settings_profiles import apply_profile

from .._fakes.projected_tools import ProjectedToolsRecorder
from .._fakes.served_routes import routes_serving_every_operation_of
from .._route_door import TEST_ROUTES_DOOR


@pytest.mark.parametrize("op", [write_env, reload_config, fleet_reload_config, apply_profile])
def test_an_operation_that_ends_the_calling_session_says_so_itself(op: object) -> None:
    said = operation_metadata_of(op).description
    assert "retires that session" in said
    assert "a later call on the same session fails" in said
    assert "the client starts a new session to go on" in said


@pytest.mark.parametrize("op", [write_env, apply_profile, set_mcp_secret_env])
def test_an_operation_that_refuses_an_unpicking_says_each_code_itself(op: object) -> None:
    said = operation_metadata_of(op).description
    for named in ("409 naming the holders", "``mcp-server-starting``", "``mcp-server-not-loaded``", "502"):
        assert named in said


@pytest.mark.parametrize("op", [reload_config, fleet_reload_config])
def test_an_operation_that_restarts_the_reloaded_workers_says_what_becomes_of_each(op: object) -> None:
    said = operation_metadata_of(op).description
    for named in (
        '``{status: "ok", env_keys, awaiting_respawn}``',
        "``recycle``",
        "``roll_deferred``",
        "restarted one at a time",
    ):
        assert named in said


def test_the_notes_follow_the_docstring_on_the_route_and_on_the_tool() -> None:
    registry = OperationRegistry()

    @operation(summary="s", tags=["t"], notes=("One note.", "Another."), no_body_reason="a sample", registry=registry)
    async def sample() -> None:
        """Do it.

        More of it.
        """

    said = "Do it.\n\nMore of it.\nOne note.\nAnother."
    meta = operation_metadata_of(sample)
    register_operation_route(
        SpecApp(), meta, path="/api/sample/notes", method="POST", action="write", door=TEST_ROUTES_DOOR.name
    )
    assert route_registry._routes["/api/sample/notes", ("POST",)].description == said
    app = SimpleNamespace(tools=ProjectedToolsRecorder())
    served = routes_serving_every_operation_of(registry)
    project_operations(app, ApiToolsConfig(enabled=True), registry=registry, routes=served)
    assert app.tools.registered["sample"]["function"].__doc__ == said
