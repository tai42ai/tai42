"""Every core router route is registered under its family's door, and the family doors declare their rows.

A family is one router module (a subpackage's modules together); its routes share one door, except
the families with two identity sources, whose routes each take the door of their own source. The
doors whose routes are all public and whose principal nothing supplies declare ``identity: public``,
no thread and nothing to start; the doors that run a tool may start a model call beside it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.doors import DoorDeclaration

_PROBE = Path(__file__).parent / "_router_route_doors.py"

# The door of every route a single-door family registers, by router module.
_FAMILY_DOORS = {
    "agents": "api:agents",
    "api_keys": "api:keys",
    "backend": "api:backend",
    "backup": "api:backup",
    "channels": "api:channels",
    "checkpoints": "api:checkpoints",
    "client_identity": "client-identity",
    "config": "api:config",
    "connections": "api:connections",
    "connectors": "api:connectors",
    "conversations.routes": "api:conversations",
    "conversations.submissions": "api:conversations-messages",
    "doors": "api:doors",
    "extensions": "api:extensions",
    "health": "health",
    "interactions.answer": "api:interactions",
    "interactions.callback": "continuation",
    "interactions.callback_react": "continuation",
    "interactions.listing": "api:interactions",
    "interactions.media": "continuation",
    "interactions.stream": "api:interactions",
    "jq_library": "api:jq-library",
    "limits": "api:limits",
    "manifest": "api:manifest",
    "marketplace": "api:marketplace",
    "media": "api:sessions",
    "media_formats": "api:media-formats",
    "member_actions": "api:member-actions",
    "members": "api:members",
    "metrics": "metrics",
    "model_call": "api:model-call",
    "notifications": "api:notifications",
    "observability": "api:observability",
    "ownership": "api:ownership",
    "presets": "api:presets",
    "principals": "api:principals",
    "resources": "api:resources",
    "runs": "api:runs",
    "sandbox": "api:sandbox",
    "sandbox_profiles": "api:sandbox",
    "schedules": "api:schedules",
    "sessions": "api:sessions",
    "setup": "api:setup",
    "states": "api:states",
    "storage": "api:storage",
    "storage_presence": "api:storage",
    "sub_mcp": "api:sub-mcp",
    "system_kinds": "api:system-kinds",
    "templates": "api:templates",
    "tool_extensions": "api:tool-extensions",
    "tool_meta": "api:tool-meta",
    "tool_runs": "api:tools",
    "tools": "api:tools",
    "variables": "api:variables",
    "well_known": "well-known",
}

# The families with two identity sources: each route's door by its path, and the door of the rest.
_SPLIT_FAMILIES: dict[str, tuple[str, dict[str, str]]] = {
    "hooks": (
        "api:hooks",
        {
            "/universal_webhook/{topic}": "hook",
            "/trigger/{token}": "trigger-link",
            "/api/hooks/trigger-links": "api:trigger-links",
            "/api/hooks/trigger-links/{name}": "api:trigger-links",
            "/api/hooks/trigger-links/{name}/share": "api:trigger-links",
            "/api/hooks/trigger-links/{name}/unshare": "api:trigger-links",
        },
    ),
    "login": ("api:auth", {"/api/login/methods": "api:login", "/api/login/claim": "api:login"}),
    "plugins": (
        "api:plugins",
        {"/{spa_path:path}": "studio", "/api/plugins/{name}/studio/{path:path}": "studio"},
    ),
    "publications": (
        "api:publications",
        {"/api/publishing": "api:publishing", "/api/publishing/tls-ask": "tls-ask"},
    ),
}


@pytest.fixture(scope="module")
def enumeration() -> dict[str, Any]:
    """The offline enumeration read in a fresh process: each route with its registering module, and the doors."""
    completed = subprocess.run([sys.executable, str(_PROBE)], capture_output=True, text=True, check=True, timeout=180)
    return json.loads(completed.stdout)


@pytest.fixture(scope="module")
def router_routes(enumeration: dict[str, Any]) -> list[dict[str, Any]]:
    return enumeration["routes"]


@pytest.fixture(scope="module")
def declared(enumeration: dict[str, Any]) -> dict[str, DoorDeclaration]:
    return {row["name"]: DoorDeclaration.model_validate(row) for row in enumeration["doors"]}


def _expected_door(module: str, path: str) -> str:
    if module in _SPLIT_FAMILIES:
        default, by_path = _SPLIT_FAMILIES[module]
        return by_path.get(path, default)
    return _FAMILY_DOORS[module]


def test_every_router_module_has_its_family_door(router_routes: list[dict[str, Any]]) -> None:
    assert {row["module"] for row in router_routes} == set(_FAMILY_DOORS) | set(_SPLIT_FAMILIES)


def test_each_route_is_registered_under_its_family_door(router_routes: list[dict[str, Any]]) -> None:
    misplaced = [
        (row["module"], row["methods"], row["path"], row["door"])
        for row in router_routes
        if row["door"] != _expected_door(row["module"], row["path"])
    ]
    assert misplaced == []


def _route(router_routes: list[dict[str, Any]], path: str, methods: list[str]) -> dict[str, Any]:
    [row] = [row for row in router_routes if row["path"] == path and row["methods"] == methods]
    return row


@pytest.mark.parametrize("path", ["/api/conversations/{route_name}/messages", "/api/conversations/{route_name}/events"])
def test_the_conversation_submissions_are_authenticated_under_the_messages_door(
    router_routes: list[dict[str, Any]], declared: dict[str, DoorDeclaration], path: str
) -> None:
    row = _route(router_routes, path, ["POST"])
    assert (row["door"], row["authed"]) == ("api:conversations-messages", True)
    assert declared["api:conversations-messages"].identity == "record"


def test_the_hooks_ingress_is_public_under_the_hook_door(
    router_routes: list[dict[str, Any]], declared: dict[str, DoorDeclaration]
) -> None:
    row = _route(router_routes, "/universal_webhook/{topic}", ["GET", "POST"])
    assert (row["door"], row["authed"]) == ("hook", False)
    assert declared["hook"].identity == "record"


def _declaration(name: str, identity: str, owner: str) -> DoorDeclaration:
    return DoorDeclaration.model_validate(
        {"name": name, "identity": identity, "thread": "none", "may_start": (), "studio_page": None, "owner": owner}
    )


@pytest.mark.parametrize(
    ("name", "identity", "owner"),
    [
        ("api:login", "public", "tai42_skeleton.routers.login"),
        ("api:publishing", "caller", "tai42_skeleton.routers.publications"),
        ("api:sandbox", "caller", "tai42_skeleton.operations.sandbox"),
        ("api:setup", "public", "tai42_skeleton.routers.setup"),
        ("health", "public", "tai42_skeleton.routers.health"),
        ("metrics", "caller", "tai42_skeleton.routers.metrics"),
        ("well-known", "public", "tai42_skeleton.routers.well_known"),
        ("client-identity", "public", "tai42_skeleton.routers.client_identity"),
        ("studio", "public", "tai42_skeleton.routers.plugins"),
        ("tls-ask", "public", "tai42_skeleton.routers.publications"),
    ],
)
def test_a_door_starting_nothing_declares_its_row(
    declared: dict[str, DoorDeclaration], name: str, identity: str, owner: str
) -> None:
    assert declared[name] == _declaration(name, identity, owner)


def test_the_agents_door_continues_no_thread_and_starts_nothing(declared: dict[str, DoorDeclaration]) -> None:
    assert declared["api:agents"] == DoorDeclaration.model_validate(
        {
            "name": "api:agents",
            "identity": "caller",
            "thread": "none",
            "may_start": (),
            "studio_page": "agents",
            "owner": "tai42_skeleton.operations.sessions.doors",
        }
    )


def test_the_model_call_door_starts_a_model_call_alone(declared: dict[str, DoorDeclaration]) -> None:
    assert declared["api:model-call"] == DoorDeclaration.model_validate(
        {
            "name": "api:model-call",
            "identity": "caller",
            "thread": "one-shot",
            "may_start": ("model-call",),
            "owner": "tai42_skeleton.operations.model_call.operation",
        }
    )


@pytest.mark.parametrize(
    "name",
    ["api:tools", "mcp", "sub-mcp", "api:conversations-messages", "schedule", "hook", "trigger-link", "continuation"],
)
def test_a_tool_door_may_start_a_model_call_beside_a_tool_run(declared: dict[str, DoorDeclaration], name: str) -> None:
    assert {"tool-run", "model-call"} <= set(declared[name].may_start)


@pytest.mark.parametrize(
    ("name", "page"),
    [
        ("api:ownership", "members"),
        ("api:limits", "members"),
        ("api:doors", "doors"),
        ("api:connections", "connectors"),
        ("api:connectors", "connectors"),
        ("api:schedules", "scheduling"),
        ("api:states", "states"),
        ("api:templates", "storage"),
        ("api:manifest", "manifest"),
        ("api:config", "settings"),
        ("api:marketplace", "marketplace"),
        ("api:media-formats", "media-formats"),
        ("api:variables", "variables"),
        ("api:publications", "publishing"),
    ],
)
def test_a_door_names_the_studio_page_that_shows_it(declared: dict[str, DoorDeclaration], name: str, page: str) -> None:
    assert declared[name].studio_page == page
