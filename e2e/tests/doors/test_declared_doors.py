"""``GET /api/doors`` on a stack that mounts every router module serves every door the stack registers.

Over ``doors_stack`` (the default router set, the stub channel registered, access control off):

- the served names are exactly the core's doors plus one ``channel:<name>`` door per registered
  channel, the same on both replicas;
- every row is a whole declaration;
- the system door is the platform's own: identity ``platform``, a one-shot run of its own that
  starts a tool run, no Studio page, owned by the app lifecycle;
- every door that runs a tool starts the model call beside the tool run; of the management doors
  ``api:schedules`` and ``api:backup`` alone, whose requests dispatch backend tools, start a tool run:
  one-shot on ``api:backup``, in a session on ``api:schedules``, whose run-once create at a session or
  an agent writes an input;
- the doors outside ``/api/*`` that run no tool start nothing and continue nothing.
"""

from __future__ import annotations

import pytest

from tai42_e2e.stack import TaiStack

from ._doors_support import (
    CORE_DOORS,
    CORE_TOOL_DOORS,
    MANAGEMENT_DOORS,
    channel_door,
    registered_channels,
    served_doors,
)

pytestmark = pytest.mark.needs("setting:default_routers=all", "setting:tai42_e2e_fixtures.stub_channel")

_DECLARATION_FIELDS = {"name", "identity", "thread", "may_start", "studio_page", "owner"}

# The doors outside ``/api/*`` and where each one's principal comes from.
_OUTSIDE_API_IDENTITIES = {
    "health": "public",
    "metrics": "caller",
    "well-known": "public",
    "client-identity": "public",
    "studio": "public",
    "published": "public",
    "published-tools": "record",
}

# The doors outside ``/api/*`` a Studio page shows.
_OUTSIDE_API_STUDIO_PAGES = {"published": "publishing"}

# The management doors whose thread is not ``one-shot``.
_MANAGEMENT_DOOR_THREADS = {"api:schedules": "session"}


async def test_every_door_the_stack_registers_is_served(doors_stack: TaiStack) -> None:
    api = doors_stack.api(port=doors_stack.port_a)
    served = await served_doors(api)
    channels = await registered_channels(api)
    assert "stub" in channels, channels

    assert set(served) == CORE_DOORS | {channel_door(name) for name in channels}
    assert all(set(row) == _DECLARATION_FIELDS for row in served.values()), served

    sibling = await served_doors(doors_stack.api(port=doors_stack.port_b))
    assert sibling == served


async def test_the_system_door_is_the_platforms_own(doors_stack: TaiStack) -> None:
    served = await served_doors(doors_stack.api())
    assert served["system"] == {
        "name": "system",
        "identity": "platform",
        "thread": "one-shot",
        "may_start": ["tool-run"],
        "studio_page": None,
        "owner": "tai42_skeleton.app.lifecycle.lifespan",
    }


async def test_tool_doors_start_the_model_call_and_management_doors_a_tool_run(doors_stack: TaiStack) -> None:
    api = doors_stack.api()
    served = await served_doors(api)
    tool_doors = CORE_TOOL_DOORS | {channel_door(name) for name in await registered_channels(api)}

    for name in sorted(tool_doors):
        assert {"tool-run", "model-call"} <= set(served[name]["may_start"]), served[name]
    for name in sorted(MANAGEMENT_DOORS):
        assert served[name]["may_start"] == ["tool-run"], served[name]
        assert served[name]["thread"] == _MANAGEMENT_DOOR_THREADS.get(name, "one-shot"), served[name]


async def test_the_doors_outside_the_api_name_their_identity_and_page(doors_stack: TaiStack) -> None:
    served = await served_doors(doors_stack.api())
    for name, identity in _OUTSIDE_API_IDENTITIES.items():
        row = served[name]
        assert (row["identity"], row["studio_page"]) == (identity, _OUTSIDE_API_STUDIO_PAGES.get(name)), row


async def test_the_doors_outside_the_api_start_nothing(doors_stack: TaiStack) -> None:
    served = await served_doors(doors_stack.api())
    for name in sorted(_OUTSIDE_API_IDENTITIES.keys() - CORE_TOOL_DOORS):
        row = served[name]
        assert (row["thread"], row["may_start"]) == ("none", []), row
