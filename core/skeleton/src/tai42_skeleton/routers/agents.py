"""HTTP routes for the agents family — ``/api/agents*`` and its sibling reads below (all AUTHED).

The agent-template family is the versioned-document family presets have, as thin adapters over
:mod:`tai42_skeleton.operations.sessions`:

* ``GET /api/agents`` — the one list: the templates in the caller's reach.
* ``POST /api/agents`` — create version 1 (the templates limit, the template's refusals).
* ``POST /api/agents/validate`` — check a draft against the template's refusals.
* ``GET /api/agents/{name}`` / ``DELETE /api/agents/{name}`` — read / delete a template.
* ``GET/POST /api/agents/{name}/versions``, ``GET .../versions/{version}``, ``PUT .../versions/{version}/tags``.
* ``POST /api/agents/{name}/rollback`` / ``.../rename`` / ``.../share`` / ``.../unshare``.
* ``GET /api/agent-defaults`` — the default tools and the default agent file's text.
* ``GET /api/agent-kinds`` — the installed agent kinds.
* ``GET /api/skills`` — the installed skills.

Every door is an operation adapter. Success bodies are ``{"data": {...}}``; failures are ``{"error": "<message>"}``.
Static paths register before ``{name}``: ``validate`` is POST-only, so a GET or DELETE of a template so named
still reaches ``{name}``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.sessions import create_agent as _create_agent_op
from tai42_skeleton.operations.sessions import delete_agent as _delete_agent_op
from tai42_skeleton.operations.sessions import get_agent as _get_agent_op
from tai42_skeleton.operations.sessions import get_agent_defaults as _get_agent_defaults_op
from tai42_skeleton.operations.sessions import get_agent_version as _get_agent_version_op
from tai42_skeleton.operations.sessions import list_agent_kinds as _list_agent_kinds_op
from tai42_skeleton.operations.sessions import list_agent_versions as _list_agent_versions_op
from tai42_skeleton.operations.sessions import list_agents as _list_agents_op
from tai42_skeleton.operations.sessions import list_skills as _list_skills_op
from tai42_skeleton.operations.sessions import rename_agent as _rename_agent_op
from tai42_skeleton.operations.sessions import rollback_agent as _rollback_agent_op
from tai42_skeleton.operations.sessions import save_agent_version as _save_agent_version_op
from tai42_skeleton.operations.sessions import set_agent_version_tags as _set_agent_version_tags_op
from tai42_skeleton.operations.sessions import share_agent as _share_agent_op
from tai42_skeleton.operations.sessions import unshare_agent as _unshare_agent_op
from tai42_skeleton.operations.sessions import validate_agent as _validate_agent_op
from tai42_skeleton.operations.sessions.doors import API_AGENTS_DOOR

# -- the template family and the kinds (operation adapters) ------------------

list_agents = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_agents_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents",
    method="GET",
    action="read",
)

create_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents",
    method="POST",
    action="write",
)

validate_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_validate_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/validate",
    method="POST",
    action="write",
)

get_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}",
    method="GET",
    action="read",
)

delete_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}",
    method="DELETE",
    action="write",
)

list_agent_versions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_agent_versions_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions",
    method="GET",
    action="read",
)

save_agent_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_save_agent_version_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions",
    method="POST",
    action="write",
)

get_agent_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_agent_version_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions/{version}",
    method="GET",
    action="read",
)

set_agent_version_tags = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_agent_version_tags_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions/{version}/tags",
    method="PUT",
    action="write",
)

rollback_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_rollback_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/rollback",
    method="POST",
    action="write",
)

rename_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_rename_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/rename",
    method="POST",
    action="write",
)

share_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/share",
    method="POST",
    action="write",
)

unshare_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/unshare",
    method="POST",
    action="write",
)

get_agent_defaults = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_agent_defaults_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agent-defaults",
    method="GET",
    action="read",
)

list_agent_kinds = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_agent_kinds_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agent-kinds",
    method="GET",
    action="read",
)

list_skills = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_skills_op),
    door=API_AGENTS_DOOR.name,
    path="/api/skills",
    method="GET",
    action="read",
)
