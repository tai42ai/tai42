"""Fixture registering, on import, one handler on every hook that runs again after the start, and a tool reloader."""

from tai42_contract.app import tai42_app

from .hook_calls import CALLS


@tai42_app.lifecycle.on_startup
def on_startup() -> None:
    CALLS.append("startup")


@tai42_app.lifecycle.on_reload
def on_reload() -> None:
    CALLS.append("reload")


@tai42_app.lifecycle.on_post_swap
def on_post_swap() -> None:
    CALLS.append("post_swap")


@tai42_app.lifecycle.on_fleet_op_applied
def on_fleet_op_applied(applied: object) -> None:
    CALLS.append("fleet_op_applied")


@tai42_app.storage.on_template_evicted
def on_template_evicted(eviction: object) -> None:
    CALLS.append("template_evicted")


@tai42_app.admin.tool_reloader("fixture_kind")
def reload_tool(action: str, name: str) -> None:
    CALLS.append(action)
