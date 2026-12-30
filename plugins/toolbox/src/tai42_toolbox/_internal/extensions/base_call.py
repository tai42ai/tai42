"""What the extensions that run their base tool by name hand that call."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.app import tai42_app
from tai42_contract.connectors import NoCallConnectionError, call_connection

_CONNECTION_ARGUMENT = "connection"


async def chosen_connection(tool_name: str, own_parameters: Collection[str]) -> dict[str, str]:
    """The ``connection`` argument that makes a call of ``tool_name`` act as the running call's connection.

    Empty where no connection is bound, where the tool declares no such argument, and where it is one of the tool's
    ``own_parameters``, which the caller fills as any other.
    """
    if _CONNECTION_ARGUMENT in own_parameters:
        return {}
    try:
        connection = call_connection()
    except NoCallConnectionError:
        return {}
    # Where the platform adds the argument, the tool's schema holds it and its function's signature does not.
    tool = await tai42_app.tools.get_tool(tool_name)
    if _CONNECTION_ARGUMENT not in tool.parameters.get("properties", {}):
        return {}
    return {_CONNECTION_ARGUMENT: connection.id}
