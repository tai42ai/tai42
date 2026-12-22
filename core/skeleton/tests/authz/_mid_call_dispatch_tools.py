"""Fixture tool module whose tool resolves another tool by name during its own call and invokes it."""

from typing import Any

from tai42_contract.app import tai42_app


@tai42_app.tools.tool
async def nested_tools(tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
    """Resolve ``tool_name`` from the process-global facet during the call and invoke it.

    Nothing is captured up front, so the only place a decision can reach this call is the shared
    dispatch seam.
    """
    [tool] = await tai42_app.tools.get_client_tools([tool_name])
    return await tool.invoke(arguments or {})
