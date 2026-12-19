"""The jq library door admits the tool run its write's held check starts.

A write that removes a library file asks every template-delete referee what holds it; the schedule referee reads the
installed scheduling backend's schedules by dispatching its export tool, a tool run under the door the write entered.
"""

from __future__ import annotations

import asyncio
import importlib

import pytest
from tai42_contract.states import StateContext
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.routers.jq_library import API_JQ_LIBRARY_DOOR
from tai42_skeleton.states.context import state_context

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures("process_app_bound", "as_the_platform", clean_server.__name__)

_SCHEDULE_TOOLS = "tests.app._fixtures.schedule_tools"
_SCHEDULING_BACKEND = Manifest.model_validate(
    {
        "tools": [
            {
                "title": "sched",
                "module": _SCHEDULE_TOOLS,
                "include": ["backend_list_schedules", "backend_delete_schedule", "backend_export_schedules"],
            }
        ]
    }
)


def test_the_held_check_of_a_library_write_reads_the_schedules_through_the_library_door(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def held() -> dict[str, list[ReferenceHolder]]:
        async with app.app_context(_SCHEDULING_BACKEND):
            monkeypatch.setattr(importlib.import_module(_SCHEDULE_TOOLS), "store", {})
            with state_context(StateContext(door=API_JQ_LIBRARY_DOOR.name, candidates=None, thread=None)):
                return await app._template_delete_referee_registry.held_templates()

    assert asyncio.run(held()) == {}
