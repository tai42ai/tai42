"""HTTP routes for the tool surface — ``/api/tools*`` and ``/api/run-tool``.

Thin adapters over operations in ``tai42_skeleton.operations.tools``, all AUTHED:

* ``GET /api/tools`` — the sorted names of the tools in the caller's reach.
* ``GET /api/tools/tags`` — the per-tool description, native-``tags``, visibility and badges map.
* ``GET /api/tools/{tool_name}/schema`` — one tool's input/output JSON schema.
* ``GET /api/tools-schema`` — the same schema view for every tool.
* ``POST /api/run-tool`` — execute an arbitrary registered tool with REAL side
  effects (full-execution privilege; hardcode-blocked from the MCP surface and
  admin-fenced at the HTTP edge).
* ``POST /api/tools/reload`` — re-register one app tool from its stored definition.
* ``POST /api/tools/remove`` — remove one app tool from the live registry.

The four reads answer the tools in the caller's reach; a tool out of it is answered as one not
registered.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.operations.tools import list_tools as _list_tools_op
from tai42_skeleton.operations.tools import reload_tool as _reload_tool_op
from tai42_skeleton.operations.tools import remove_tool as _remove_tool_op
from tai42_skeleton.operations.tools import run_tool as _run_tool_op
from tai42_skeleton.operations.tools import tool_schema as _tool_schema_op
from tai42_skeleton.operations.tools import tool_tags as _tool_tags_op
from tai42_skeleton.operations.tools import tools_schema as _tools_schema_op
from tai42_skeleton.routers._tool_call import read_tool_call
from tai42_skeleton.routers.paths import RUN_TOOL_PATH

list_tools = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_tools_op),
    door=API_TOOLS_DOOR.name,
    path="/api/tools",
    method="GET",
    action="read",
)

tool_tags = register_operation_route(
    tai42_app,
    operation_metadata_of(_tool_tags_op),
    door=API_TOOLS_DOOR.name,
    path="/api/tools/tags",
    method="GET",
    action="read",
)

tool_schema = register_operation_route(
    tai42_app,
    operation_metadata_of(_tool_schema_op),
    door=API_TOOLS_DOOR.name,
    path="/api/tools/{tool_name}/schema",
    method="GET",
    action="read",
)

tools_schema = register_operation_route(
    tai42_app,
    operation_metadata_of(_tools_schema_op),
    door=API_TOOLS_DOOR.name,
    path="/api/tools-schema",
    method="GET",
    action="read",
)

run_tool = register_operation_route(
    tai42_app,
    operation_metadata_of(_run_tool_op),
    door=API_TOOLS_DOOR.name,
    path=RUN_TOOL_PATH,
    method="POST",
    context_extractor=read_tool_call,
    action="fenced",
)

reload_tool = register_operation_route(
    tai42_app,
    operation_metadata_of(_reload_tool_op),
    door=API_TOOLS_DOOR.name,
    path="/api/tools/reload",
    method="POST",
    action="fenced",
)

remove_tool = register_operation_route(
    tai42_app,
    operation_metadata_of(_remove_tool_op),
    door=API_TOOLS_DOOR.name,
    path="/api/tools/remove",
    method="POST",
    action="fenced",
)
