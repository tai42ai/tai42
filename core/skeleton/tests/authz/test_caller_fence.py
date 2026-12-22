"""The admin-only FENCE in the request caller's tool decision, over the real fenced/secret routes.

Boots the live stack with the config router (a ``secret`` GET, a ``fenced`` POST and a
grantable ``read`` GET on neighbouring paths) over a faked policy store and decides each
dispatch through the real :func:`authorize_caller_tool_call`. A fenced/secret operation is
admin-only to a dispatching caller exactly as over its route, with the same hard-fence cause;
the grantable operation beside it is still allowed.
"""

from __future__ import annotations

import asyncio
import logging

from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.resolver import resolve_dispatch
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import PermissionDeniedError

from ._caller_decision import decide_as, denied_as
from .conftest import GRANTABLE_PATH, SECRET_PATH

_SECRET_OP = "read_env"  # GET /api/config/env — the secret env dump
_FENCED_OP = "write_env"  # POST /api/config/env
_GRANTABLE_OP = "read_mode"  # GET /api/config/mode


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "api_tools": {"enabled": True},
            # Config router only: it carries the secret/fenced/grantable triple.
            "routers_modules": ["tai42_skeleton.routers.config"],
            "default_routers": "none",
        }
    )


def test_the_config_operations_project_as_tools_with_the_action_classes_the_matrix_assumes(
    config_route_policies,
) -> None:
    # If these stopped projecting, every dispatch below would pass through as a
    # non-operation and the denies would be vacuous.
    async def run() -> None:
        async with app.app_context(_manifest()):
            projected = await app.tools.get_tools()
            for name in (_SECRET_OP, _FENCED_OP, _GRANTABLE_OP):
                assert name in projected, f"{name} is not projected as an MCP tool"
                assert resolve_dispatch(name, {}, tool_registry=None, preset_manager=None) is not None, (
                    f"{name} does not resolve to an operation at the tool edge"
                )

            from tai42_skeleton.access_control.role_gate import resolve_route_meta

            secret = resolve_route_meta(SECRET_PATH, "GET")
            fenced = resolve_route_meta(SECRET_PATH, "POST")
            grantable = resolve_route_meta(GRANTABLE_PATH, "GET")
            assert secret is not None
            assert secret.action == "secret"
            assert fenced is not None
            assert fenced.action == "fenced"
            assert grantable is not None
            assert grantable.action == "read"

    asyncio.run(run())


def test_a_secret_operation_is_denied_to_a_non_admin_caller(config_route_policies, caplog) -> None:
    # Both base-tier terms allow for this caller, so the deny is the per-tag LEVEL pass,
    # carrying the same hard-fence cause the HTTP edge records.
    async def run() -> PermissionDeniedError:
        async with app.app_context(_manifest()):
            with caplog.at_level(logging.WARNING):
                return await denied_as("editor-key", ("*",), _SECRET_OP)

    error = asyncio.run(run())

    assert f"GET {SECRET_PATH} is not permitted for 'editor-key'" in str(error)
    assert any("hard-fence" in record.getMessage() for record in caplog.records)


def test_a_fenced_operation_is_denied_to_a_non_admin_caller(config_route_policies) -> None:
    async def run() -> PermissionDeniedError:
        async with app.app_context(_manifest()):
            return await denied_as("editor-key", ("*",), _FENCED_OP, {"env": {"A": "1"}})

    assert f"POST {SECRET_PATH} is not permitted for 'editor-key'" in str(asyncio.run(run()))


def test_a_secret_operation_is_allowed_to_an_admin_caller(config_route_policies) -> None:
    # ALLOW parity, so the denies above are not vacuous.
    async def run() -> None:
        async with app.app_context(_manifest()):
            await decide_as("root", ("*",), _SECRET_OP)

    asyncio.run(run())


def test_a_grantable_operation_the_caller_holds_is_still_allowed(config_route_policies) -> None:
    # The fence closes the admin-only classes and nothing else.
    async def run() -> None:
        async with app.app_context(_manifest()):
            await decide_as("editor-key", ("*",), _GRANTABLE_OP)

    asyncio.run(run())


def test_a_caller_without_the_scope_is_still_denied_at_the_scope_layer(config_route_policies) -> None:
    # The base tier is untouched by the fence: a scope shortfall denies before any
    # level question is asked.
    config_route_policies.add_policy("narrow", scopes=["other"])

    async def run() -> PermissionDeniedError:
        async with app.app_context(_manifest()):
            return await denied_as("narrow", ("other",), _GRANTABLE_OP)

    assert "insufficient scope" in str(asyncio.run(run()))
