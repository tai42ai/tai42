"""The core's door declarations whose owners a build does not re-import.

A router module's family door is declared at the module's own import, which every build re-fires.
The doors below are owned by modules a build leaves cached — a kit module, an app module, a feature
module, an operation leaf — so each generation receives them from this one declaring step, from the
declaration its owner holds.
"""

from __future__ import annotations

from tai42_kit.backend.schedule_fire import SCHEDULE_DOOR
from tai42_kit.doors import register_door

from tai42_skeleton.app.lifecycle.lifespan import SYSTEM_DOOR
from tai42_skeleton.app.serving_core import MCP_DOOR
from tai42_skeleton.app.sub_mcp_app import SUB_MCP_DOOR
from tai42_skeleton.connectors.command_server.platform_calls import CODE_DOOR
from tai42_skeleton.hooks.managers.base_hooks_manager import HOOK_DOOR
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR
from tai42_skeleton.media_formats.convert import MEDIA_CONVERSION_DOOR
from tai42_skeleton.operations.model_call.operation import API_MODEL_CALL_DOOR
from tai42_skeleton.operations.sessions.doors import API_AGENTS_DOOR, API_SESSIONS_DOOR
from tai42_skeleton.operations.storage import API_STORAGE_DOOR
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.publications.doors import PUBLISHED_DOOR, PUBLISHED_TOOLS_DOOR
from tai42_skeleton.sessions.engine_door import ENGINE_DOOR

CORE_DOORS = (
    MCP_DOOR,
    SUB_MCP_DOOR,
    SCHEDULE_DOOR,
    CONTINUATION_DOOR,
    HOOK_DOOR,
    API_STORAGE_DOOR,
    API_TOOLS_DOOR,
    API_MODEL_CALL_DOOR,
    API_AGENTS_DOOR,
    API_SESSIONS_DOOR,
    ENGINE_DOOR,
    CODE_DOOR,
    MEDIA_CONVERSION_DOOR,
    PUBLISHED_DOOR,
    PUBLISHED_TOOLS_DOOR,
    SYSTEM_DOOR,
)


def declare_core_doors() -> None:
    """Register the core's build-cached doors into the generation under construction."""
    for declaration in CORE_DOORS:
        register_door(declaration)
