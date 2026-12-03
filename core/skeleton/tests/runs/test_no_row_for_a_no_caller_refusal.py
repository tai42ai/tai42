"""A projected operation refused with no caller logged in opens no run and leaves no row."""

from __future__ import annotations

import asyncio

import pytest

import tai42_skeleton.authz.caller as caller_module
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.runs import chokepoint

from .conftest import FakeRunIndexPg

pytestmark = pytest.mark.usefixtures("door_context")

_OPERATION = "list_system_kinds"


def test_a_projected_operation_refused_with_no_caller_logged_in_leaves_no_row(
    pg: FakeRunIndexPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(caller_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _component: True)
    manifest = Manifest.model_validate(
        {
            "routers_modules": ["tai42_skeleton.routers.system_kinds"],
            "api_tools": {"enabled": True},
            "default_routers": "none",
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            with pytest.raises(PermissionDeniedError, match="no caller identity"):
                await app.tools.run_tool(_OPERATION, {})

    asyncio.run(run())
    assert pg.rows == []
