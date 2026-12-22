"""The connection a tool call acts as: the connector its item names, and the ``connection`` argument.

A tool of an item that ships or uses a connector receives, at each call, the acting principal's
connection of that connector. The tools of an item whose connector is ``many`` declare one more
argument, ``connection`` — the id of the connection the call acts as —, which the seam takes out of
the call's arguments before the tool sees them; a ``one`` connector's tools carry none. A managed
entry's tools declare it the same way, and its managed request takes it out.
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import TransformedTool

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.connectors.providers.registry import get_connector, get_connector_staged
from tai42_skeleton.connectors.runtime.resolver import resolve_connection

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from fastmcp.tools import Tool
    from tai42_contract.connectors.installed import InstalledConnector
    from tai42_contract.connectors.models import ResolvedConnection

    from tai42_skeleton.manifest import Manifest

CONNECTION_ARGUMENT = "connection"


def tool_body(tool: Tool) -> Callable[..., Any] | None:
    """The function a tool's call runs: a function tool's own, a transformed tool's base's."""
    current: Tool = tool
    while isinstance(current, TransformedTool):
        current = current.parent_tool
    return current.fn if isinstance(current, FunctionTool) else None


def connector_of(manifest: Manifest, fn: Callable[..., Any]) -> str | None:
    """The connector the ``tools`` row of ``fn``'s module names, or ``None``.

    An object is served by its bound ``__call__``, which another module may have written: the object's ``__module__`` is
    read. Whatever ``functools.wraps`` or ``functools.update_wrapper`` made has the module of what it wraps.
    """
    declared = fn.__self__ if inspect.ismethod(fn) and fn.__name__ == "__call__" else fn
    return manifest.connector_of_module(getattr(declared, "__module__", "") or "")


def declare_connection_argument(manifest: Manifest, tool: FunctionTool) -> None:
    """Add the ``connection`` argument to ``tool``'s input schema where its item's connector is ``many``.

    Read at bind time, from the connectors the build is registering.
    """
    connector_id = connector_of(manifest, tool.fn)
    if connector_id is None or not takes_connection_argument(connector_id):
        return
    properties = tool.parameters.setdefault("properties", {})
    refuse_an_own_connection_argument(tool.name, connector_id, properties)
    properties[CONNECTION_ARGUMENT] = {"type": "string", "description": connection_argument_description(connector_id)}


def takes_connection_argument(connector_id: str) -> bool:
    """Whether the tools that use ``connector_id`` declare ``connection``: the connector is ``many``.

    Read at bind time, from the connectors the build is registering.
    """
    return _is_many(connector_id, get_connector_staged)


def connection_argument_description(connector_id: str) -> str:
    """The description of the ``connection`` argument of a tool that uses ``connector_id``."""
    return f"The id of the connection of {connector_id} this call acts as; name one where you hold several."


def refuse_an_own_connection_argument(tool_name: str, connector_id: str, properties: Mapping[str, Any]) -> None:
    """Refuse a tool whose own arguments ``properties`` already name ``connection``."""
    if CONNECTION_ARGUMENT in properties:
        raise ValueError(
            f"tool {tool_name!r} has an argument {CONNECTION_ARGUMENT!r} of its own; the tools of an item using the "
            f"many connector {connector_id} take that argument from the connector seam"
        )


def _is_many(connector_id: str, installed: Callable[[str], InstalledConnector]) -> bool:
    try:
        return installed(connector_id).cardinality == "many"
    except KeyError:
        # Not installed: the resolver refuses it at the call, naming the connector.
        return False


async def resolve_call_connection(
    manifest: Manifest, fn: Callable[..., Any], arguments: dict[str, Any]
) -> ResolvedConnection | None:
    """The acting principal's connection of the connector ``fn``'s item names, or ``None`` where it names none.

    A ``many`` connector's ``connection`` argument is taken out of ``arguments`` and chooses the connection.
    """
    connector_id = connector_of(manifest, fn)
    if connector_id is None:
        return None
    chosen = arguments.pop(CONNECTION_ARGUMENT, None) if _is_many(connector_id, get_connector) else None
    return await resolve_connection(connector_id, acting_principal(), chosen)


__all__ = [
    "CONNECTION_ARGUMENT",
    "connection_argument_description",
    "connector_of",
    "declare_connection_argument",
    "refuse_an_own_connection_argument",
    "resolve_call_connection",
    "takes_connection_argument",
    "tool_body",
]
