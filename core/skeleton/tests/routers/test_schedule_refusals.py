"""A create of a schedule the backend cannot represent, through the real binding and the kit's schedule branch."""

from __future__ import annotations

import json

import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.routers import schedules as router

from .._fakes.mcp_surface import clean_server
from .._http_requests import http_request
from .._http_responses import response_json

pytestmark = pytest.mark.usefixtures("door_context", clean_server.__name__, "access_control_off")

_MANIFEST = {
    "extensions_modules": ["tests.app._fixtures.refusing_schedule_ext"],
    "tools": [
        {
            "title": "sched-fxt",
            "module": "tests.app._fixtures.schedule_tools",
            "include": ["demo_report", "backend_list_schedules", "backend_get_schedule", "backend_delete_schedule"],
            "extensions": {"demo_report": [["schedule_task"]]},
        }
    ],
}


@pytest.mark.parametrize(
    ("name", "cadence", "refusal"),
    [
        (
            "my schedule",
            {"kind": "interval", "every": 60},
            "the acme backend cannot hold a schedule named 'my schedule': a name holds no space",
        ),
        (
            "nightly",
            {"kind": "interval", "every": 60, "relative": True},
            "the acme backend cannot fire this cadence: an interval runs on its own clock",
        ),
    ],
    ids=["name", "cadence"],
)
async def test_a_create_the_backend_cannot_represent_is_a_400_with_the_reason(
    name: str, cadence: dict[str, object], refusal: str
) -> None:
    body = {"target_kind": "tool", "target_name": "demo_report", "schedule_name": name, "cadence": cadence}
    async with app.app_context(Manifest.model_validate(_MANIFEST)):
        answer = await router.create_schedule(
            http_request("POST", "/api/schedules", body=json.dumps(body).encode(), after_body="disconnect")
        )
    assert answer.status_code == 400
    assert response_json(answer) == {"error": refusal}
