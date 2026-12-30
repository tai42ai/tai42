""":func:`authorize_submitted_tool`, which ``submit_run`` and ``create_schedule`` call
before recording a caller-named tool, driven end to end on the LIVE stack.

A fenced operation is admin-only (the non-admin submitter HOLDS the route's scope, so the
deny is the per-tag level pass alone); a capability tool carries no per-call decision and
passes; a grantable operation passes for a caller holding its scope.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.backend import SCHEDULE_CADENCE_KEY, SCHEDULE_NAME_KEY

from tai42_skeleton.access_control import role_grants as role_grants_module
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations._submitted_tool_authz import authorize_submitted_tool
from tai42_skeleton.operations.errors import PermissionDeniedError

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_request_caller_id
from ..access_control.conftest import (
    FakeAccessControlPg,
    FakeRedis,
    install_access_control_stores,
)

_PROBE_ROUTER = "tests.authz._fixtures.execution_probe"
_FENCED_OP = "exec_probe_fenced"
_FENCED_PATH = "/api/exec-probe/deploy/fenced"
_GRANTABLE_OP = "exec_probe_read"
_GRANTABLE_PATH = "/api/exec-probe/read"
# A plain manifest tool: not an operation, so a capability tool.
_CAPABILITY_TOOL = "shout"
_PROBE_SCOPE = "probe"

_FENCED_ARGS = {"target": "deploy", "mark": "m"}
_GRANTABLE_ARGS = {"mark": "m"}


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "api_tools": {"enabled": True},
            "extensions_modules": ["tests.app._fixtures.schedule_ext"],
            "tools": [
                {"title": "fxt", "module": "tests.app._fixtures.extended_tools", "include": ["shout"]},
                {"title": "sched", "module": "tests.app._fixtures.schedule_tools", "include": ["plain_task"]},
            ],
            # Exactly the probe router: it carries both action-classes the matrix needs.
            "routers_modules": [_PROBE_ROUTER],
            "default_routers": "none",
        }
    )


@pytest.fixture(autouse=True)
def _isolate_registries(unbound_with_registries_restored) -> None:
    """Replace the package's registry rebuild with a snapshot and restore: this suite boots a full
    app whose start() repopulates both registries from the probe manifest, so the probe router's
    operations and routes can never leak into another suite's registry view."""


@pytest.fixture
def ac(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """A faked policy store carrying the probe routes and the two submitter keys the
    matrix drives: ``k-admin`` (condition-free ``"*"``, the admin discriminator) and
    ``k-scoped`` (holds the scope both probe routes are mapped to, and is NOT admin).
    Access control is on: a submitted tool is decided only then."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    redis = FakeRedis()
    pg.add_route(_FENCED_PATH, _PROBE_SCOPE)
    pg.add_route(_GRANTABLE_PATH, _PROBE_SCOPE)
    pg.add_policy("k-admin", scopes=["*"])
    pg.add_policy("k-scoped", scopes=[_PROBE_SCOPE])
    install_access_control_stores(monkeypatch, pg, redis)
    # The route index and the grant cache are process-global; rebuild both against this
    # test's registry so no earlier boot's index or grant map leaks in.
    reset_route_index()
    role_grants_module.reset_role_grants_cache()
    return pg


def test_a_fenced_tool_is_denied_for_a_non_admin_submitter(ac) -> None:
    # The submitter HOLDS the route's scope, so the scope pass allows: the deny is purely
    # the per-tag LEVEL pass fencing the operation to an admin.
    async def run() -> None:
        async with app.app_context(_manifest()):
            with (
                bound_request_caller_id("k-scoped"),
                pytest.raises(PermissionDeniedError, match=f"POST {_FENCED_PATH} is not permitted"),
            ):
                await authorize_submitted_tool(_FENCED_OP, _FENCED_ARGS)

    asyncio.run(run())


def test_a_fenced_tool_is_allowed_for_an_admin_submitter(ac) -> None:
    # ALLOW parity, so the deny above is not vacuous: the same submission under an admin
    # key is authorized (no raise).
    async def run() -> None:
        async with app.app_context(_manifest()):
            with bound_request_caller_id("k-admin"):
                await authorize_submitted_tool(_FENCED_OP, _FENCED_ARGS)

    asyncio.run(run())


def test_a_capability_tool_passes_for_either_submitter(ac) -> None:
    # A non-operation has no route, so no per-call scope model exists for it at any edge;
    # it passes for the scope-holder and the admin alike.
    async def run() -> None:
        async with app.app_context(_manifest()):
            with bound_request_caller_id("k-scoped"):
                await authorize_submitted_tool(_CAPABILITY_TOOL, {"text": "hi"})
            with bound_request_caller_id("k-admin"):
                await authorize_submitted_tool(_CAPABILITY_TOOL, {"text": "hi"})

    asyncio.run(run())


def test_a_grantable_operation_the_caller_holds_passes(ac) -> None:
    # A grantable read the non-admin holds the route's scope for is authorized — the fix
    # denies the fence, not every submission.
    async def run() -> None:
        async with app.app_context(_manifest()):
            with bound_request_caller_id("k-scoped"):
                await authorize_submitted_tool(_GRANTABLE_OP, _GRANTABLE_ARGS)

    asyncio.run(run())


@pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "preset_manager_restored")
def test_a_submitted_preset_is_decided_on_the_arguments_it_makes(ac) -> None:
    async def run() -> None:
        async with app.app_context(_manifest()):
            await app.preset_manager.register(
                "probe_move",
                _FENCED_OP,
                {},
                [["schedule_task"]],
                "d",
                input_schema={
                    "type": "object",
                    "properties": {"where": {"type": "string"}},
                    "required": ["where"],
                    "additionalProperties": False,
                },
                input_map="{target: .where}",
            )
            schedule = {SCHEDULE_NAME_KEY: "nightly", SCHEDULE_CADENCE_KEY: {"kind": "crontab", "minute": "0"}}
            calls = (
                ("probe_move", {"where": "deploy"}),
                ("probe_move_schedule_task", {"where": "deploy", **schedule}),
            )
            for name, arguments in calls:
                with bound_request_caller_id("k-admin"):
                    await authorize_submitted_tool(name, arguments)
                with (
                    bound_request_caller_id("k-scoped"),
                    pytest.raises(PermissionDeniedError, match=f"POST {_FENCED_PATH} is not permitted"),
                ):
                    await authorize_submitted_tool(name, arguments)

    asyncio.run(run())


@pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "preset_manager_restored")
def test_a_submitted_preset_whose_inputs_cannot_be_made_is_decided_on_what_was_typed(ac) -> None:
    # The run may complete the inputs, and decides again on what the preset makes there.
    async def run() -> None:
        async with app.app_context(_manifest()):
            await app.preset_manager.register("probe_deploy", _FENCED_OP, {"target": "deploy"}, [], "d")
            await app.preset_manager.register(
                "probe_move",
                _FENCED_OP,
                {},
                [],
                "d",
                input_schema={"type": "object", "properties": {"where": {"type": "string"}}},
                input_map="{target: .where}",
            )
            with bound_request_caller_id("k-admin"):
                await authorize_submitted_tool("probe_deploy", {"day": "mon"})
                with pytest.raises(PermissionDeniedError, match="missing path argument 'target'"):
                    await authorize_submitted_tool("probe_move", {"where": 1})

    asyncio.run(run())
