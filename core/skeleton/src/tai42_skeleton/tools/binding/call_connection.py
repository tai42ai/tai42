"""The connection a tool call acts as: the connector its item or server names, and the ``connection`` argument.

A tool of an item that ships or uses a connector receives, at each call, the acting principal's
connection of that connector. The tools of an item whose connector is ``many`` declare one more
argument, ``connection`` — the id of the connection the call acts as —, which the seam reads and
never hands to the tool's function; a ``one`` connector's tools carry none.

A tool of an MCP server that acts as a connection, a mounted server or a manifest entry with ``managed``, is
called with one bound the same way. Its function takes the ``connection`` argument itself, so whatever runs the
tool again hands it on.

A preset that presents its base's ``connection`` passes its caller's choice on. One that fixes it, or
that makes its base's arguments from an authored input, chooses the connection itself: it is known once
the base's arguments are made, so it is resolved in the preset's run, at every door and in every branch.
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any

from fastmcp.server.dependencies import without_injected_parameters
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import TransformedTool
from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.call import bound_call_connection

from tai42_skeleton.connectors.providers.registry import get_connector_staged
from tai42_skeleton.connectors.runtime.resolver import SeveralConnectionsHeldError, resolve_connection
from tai42_skeleton.runs.connections_used import note_connection_used
from tai42_skeleton.tools.binding.preset_tool import PresetTool, base_tool_of
from tai42_skeleton.tools.binding.resolution import mcp_server_title

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from contextlib import AbstractContextManager

    from fastmcp.tools import Tool
    from tai42_contract.connectors.models import ResolvedConnection

    from tai42_skeleton.connectors.managed_listing import MountedServer
    from tai42_skeleton.connectors.providers.registry import ConnectorUse
    from tai42_skeleton.manifest import Manifest

    type ConnectorOf = Callable[[Callable[..., Any]], str | None]

CONNECTION_ARGUMENT = "connection"

# How the innermost dispatch reads a function's connector: a preset that chooses its connection resolves it inside
# that dispatch.
_dispatch_connector_of: ContextVar[ConnectorOf] = ContextVar("tai42_call_connection_connector_of")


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
    return manifest.connector_of_module(_module_of(fn))


def _called_connector_of(
    manifest: Manifest, mounted_servers: Mapping[str, MountedServer], fn: Callable[..., Any]
) -> str | None:
    """The connector a call of ``fn`` acts by: its MCP server's, else the one its ``tools`` row names."""
    title = mcp_server_title(_module_of(fn))
    if title is None:
        return connector_of(manifest, fn)
    mounted = mounted_servers.get(title)
    if mounted is not None:
        return mounted.ref.connector_id
    entry = manifest.mcp_map.get(title)
    return None if entry is None or entry.managed is None else entry.managed.connector_id


def _module_of(fn: Callable[..., Any]) -> str:
    declared = fn.__self__ if inspect.ismethod(fn) and fn.__name__ == "__call__" else fn
    return getattr(declared, "__module__", "") or ""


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

    Read from the connectors in force where the caller runs: at bind time, those the build is registering.
    """
    try:
        return get_connector_staged(connector_id).cardinality == "many"
    except KeyError:
        # Not installed: the resolver refuses it at the call, naming the connector.
        return False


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


def takes_the_seams_connection(tool: FunctionTool) -> bool:
    """Whether ``tool`` declares the ``connection`` the seam added, which its function does not take."""
    if CONNECTION_ARGUMENT not in tool.parameters.get("properties", {}):
        return False
    return CONNECTION_ARGUMENT not in inspect.signature(without_injected_parameters(tool.fn)).parameters


def _is_called_with_a_connection(tool: FunctionTool) -> bool:
    """Whether a call of ``tool`` names its connection: in the seam's argument, or in its server's tools' own."""
    if mcp_server_title(_module_of(tool.fn)) is None:
        return takes_the_seams_connection(tool)
    return CONNECTION_ARGUMENT in tool.parameters.get("properties", {})


def _presented_base(tool: Tool) -> FunctionTool | None:
    """The function tool whose ``connection`` argument a caller of ``tool`` gives, or ``None`` where it gives none.

    A preset's authored input is the author's own, a property named ``connection`` in it included.
    """
    while isinstance(tool, PresetTool):
        if tool.authored_input or CONNECTION_ARGUMENT not in tool.parameters.get("properties", {}):
            return None
        tool = tool.parent_tool
    return tool if isinstance(tool, FunctionTool) else None


def presents_the_seams_connection(tool: Tool) -> bool:
    """Whether the ``connection`` argument a caller of ``tool`` gives is the one the seam added."""
    base = _presented_base(tool)
    return base is not None and takes_the_seams_connection(base)


def _chosen_by_its_caller(tool: Tool) -> bool:
    """Whether a caller of ``tool`` chooses its connection."""
    base = _presented_base(tool)
    return base is not None and _is_called_with_a_connection(base)


def chosen_by_a_preset(tool: Tool) -> bool:
    """Whether ``tool`` is a preset that chooses the connection of its calls in its own run, or is made over one."""
    base = base_tool_of(tool)
    return isinstance(base, FunctionTool) and _is_called_with_a_connection(base) and not _chosen_by_its_caller(tool)


def platform_arguments_of(
    manifest: Manifest, mounted_servers: Mapping[str, MountedServer], tool: Tool
) -> frozenset[str]:
    """The arguments a caller of ``tool`` gives that the platform added to it: ``connection``, or none.

    A tool that uses a ``many`` connector is refused at bind where it has a ``connection`` of its own, so the one it
    declares is the platform's.
    """
    base = _presented_base(tool)
    if base is None or CONNECTION_ARGUMENT not in base.parameters.get("properties", {}):
        return frozenset()
    connector_id = _called_connector_of(manifest, mounted_servers, base.fn)
    if connector_id is None or not takes_connection_argument(connector_id):
        return frozenset()
    return frozenset({CONNECTION_ARGUMENT})


def _chooses_the_connection(preset: PresetTool) -> bool:
    return _chosen_by_its_caller(preset.parent_tool) and not _chosen_by_its_caller(preset)


def branch_module(preset: PresetTool) -> str:
    """The module a branch over ``preset`` is attributed to: its base function's, whose connector the branch then uses.

    This module, which no ``tools`` row names, where the preset chooses the connection of its calls: the branch's own
    call acts as none.
    """
    fn = tool_body(preset)
    return __name__ if fn is None or chosen_by_a_preset(preset) else _module_of(fn)


async def call_connection_of(
    manifest: Manifest,
    mounted_servers: Mapping[str, MountedServer],
    tool: Tool | None,
    arguments: Mapping[str, Any],
    *,
    admitted: ConnectorUse | None = None,
) -> AbstractContextManager[None]:
    """Resolve the acting principal's connection of the connector ``tool``'s item or server uses, noted on the run.

    The returned context binds it for the call alone. It binds none, so a nested call never reads its caller's, where
    no connector is used, where a preset chooses the connection in its run (:func:`preset_connection_of`), and where
    the principal holds several and ``tool`` takes no ``connection`` to name one: such a branch runs its tool by calls
    that each name their own. ``admitted`` is the use of a connector the dispatch gate admitted for this call.
    """
    connector_of_fn = partial(_called_connector_of, manifest, mounted_servers)
    fn = None if tool is None or chosen_by_a_preset(tool) else tool_body(tool)
    if tool is None or fn is None:
        return _dispatching(connector_of_fn, None)
    if _chosen_by_its_caller(tool):
        chosen = arguments.get(CONNECTION_ARGUMENT)
        return _dispatching(connector_of_fn, await _resolved(connector_of_fn, fn, chosen, admitted=admitted))
    try:
        connection = await _resolved(connector_of_fn, fn, None, admitted=admitted)
    except SeveralConnectionsHeldError:
        connection = None
    return _dispatching(connector_of_fn, connection)


async def preset_connection_of(
    preset: PresetTool, base_arguments: Mapping[str, Any]
) -> AbstractContextManager[None] | None:
    """The connection ``preset`` chooses in ``base_arguments``, resolved and noted, as the context that binds it.

    ``None`` where it chooses none: the call's own connection stands.
    """
    fn = tool_body(preset)
    if fn is None or not _chooses_the_connection(preset):
        return None
    return bound_call_connection(
        await _resolved(_dispatch_connector_of.get(), fn, base_arguments.get(CONNECTION_ARGUMENT))
    )


async def _resolved(
    connector_of_fn: ConnectorOf,
    fn: Callable[..., Any],
    chosen: str | None,
    *,
    admitted: ConnectorUse | None = None,
) -> ResolvedConnection | None:
    connector_id = connector_of_fn(fn)
    if connector_id is None:
        return None
    connection = await resolve_connection(connector_id, acting_principal(), chosen, admitted=admitted)
    note_connection_used(connection)
    return connection


@contextmanager
def _dispatching(connector_of_fn: ConnectorOf, connection: ResolvedConnection | None) -> Iterator[None]:
    token = _dispatch_connector_of.set(connector_of_fn)
    try:
        with bound_call_connection(connection):
            yield
    finally:
        _dispatch_connector_of.reset(token)


__all__ = [
    "CONNECTION_ARGUMENT",
    "branch_module",
    "call_connection_of",
    "connection_argument_description",
    "connector_of",
    "declare_connection_argument",
    "platform_arguments_of",
    "presents_the_seams_connection",
    "preset_connection_of",
    "refuse_an_own_connection_argument",
    "takes_connection_argument",
    "takes_the_seams_connection",
    "tool_body",
]
