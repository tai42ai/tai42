"""Operations projected as MCP tools onto a tools host that records each projected tool."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from tai42_contract.manifest import ApiToolsConfig
from tests._fakes.served_routes import routes_serving_every_operation_of

from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.registry import OperationRegistry


class ProjectedToolsRecorder:
    """``registered`` maps each projected tool's name to its ``force``, ``tags``, ``annotations`` and ``function``."""

    def __init__(self) -> None:
        self.registered: dict[str, dict[str, Any]] = {}

    def tool(
        self, *, force: bool, name: str, tags: set, annotations: object, meta: Any, tool_refs: Any
    ) -> Callable[[Any], Any]:
        def decorator(func: Any) -> Any:
            self.registered[name] = {"force": force, "tags": tags, "annotations": annotations, "function": func}
            return func

        return decorator


def projected_operation_tools(registry: OperationRegistry, config: ApiToolsConfig) -> dict[str, Any]:
    """Project ``registry``'s operations as ``config`` admits them and return each projected function by tool name."""
    recorder = ProjectedToolsRecorder()
    project_operations(
        SimpleNamespace(tools=recorder), config, registry=registry, routes=routes_serving_every_operation_of(registry)
    )
    return {name: tool["function"] for name, tool in recorder.registered.items()}
