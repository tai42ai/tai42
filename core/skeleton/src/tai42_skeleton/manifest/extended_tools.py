"""Whether a manifest may bind a tool its ``extensions`` maps name, read from the manifest alone.

The start refuses an extended tool nothing binds. A document shows some of these itself; what it cannot
show, such as the tools a module registers, counts as bound here and is the start's to judge.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.manifest import ToolsConfig

from tai42_skeleton.manifest import selection_admits
from tai42_skeleton.manifest.curated_operation import KeptOut
from tai42_skeleton.tools.naming import is_served_under, prefix_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from tai42_contract.manifest import ApiToolsConfig, TaiMCPConfig

    from tai42_skeleton.manifest import Manifest
    from tai42_skeleton.manifest.curated_operation import CuratedOperation

    #: What an ``api_tools`` curation makes of the operation of a name, ``None`` where no operation has it.
    type CuratedOperationOf = Callable[[str, ApiToolsConfig], CuratedOperation | None]


def _server_of(manifest: Manifest, name: str) -> TaiMCPConfig | None:
    """The ``mcp`` entry whose served names ``name`` is one of by its prefix, ``None`` for a name of none."""
    return next((entry for entry in manifest.mcp if is_served_under(entry.title, name)), None)


def may_bind_tool(manifest: Manifest, name: str, curated_operation: CuratedOperationOf) -> bool:
    """Whether something ``manifest`` names may bind the tool ``name``; ``False`` only where it shows nothing does.

    A name on an ``include`` list counts, whether or not its entry has the tool. A name carrying an ``mcp``
    entry's prefix is otherwise that entry's alone, and one carrying another prefix may be a connector's
    server's. Any other may come from a ``tools`` entry whose selection admits it, or from a module the
    manifest names outside ``tools``, which has no selection.
    """
    if name in manifest.tools_list:
        return True
    operation = curated_operation(name, manifest.api_tools)
    if operation is not None and operation.kept_out is None:
        return True
    server = _server_of(manifest, name)
    if server is not None:
        return selection_admits(name, server.include, server.exclude)
    if prefix_of(name) is not None or manifest.plugin_modules:
        return True
    return any(selection_admits(name, entry.include, entry.exclude) for entry in manifest.tools)


def refuse_extensions_of_unbound_tools(manifest: Manifest, curated_operation: CuratedOperationOf) -> None:
    """Raise ``ValueError`` for the first extended tool of ``manifest`` that :func:`may_bind_tool` says nothing binds.

    An operation ``api_tools`` extends and itself keeps off the tools is refused unless an entry's ``include`` names
    it: its extensions are for that operation, not for a tool a module may hold under the name.

    The text names the entry that extends the tool, the tool, what keeps it out and what to change.
    """
    carriers = [
        *((f"tools[{entry.title}]", entry) for entry in manifest.tools),
        *((f"mcp[{entry.title}]", entry) for entry in manifest.mcp),
        ("api_tools", manifest.api_tools),
    ]
    for path, entry in carriers:
        for name in entry.extensions:
            operation = curated_operation(name, manifest.api_tools) if entry is manifest.api_tools else None
            kept_out = None if operation is None else operation.kept_out
            if name in manifest.tools_list or (kept_out is None and may_bind_tool(manifest, name, curated_operation)):
                continue
            if kept_out is None:
                kept_out = _kept_out_by(manifest, name, path if isinstance(entry, ToolsConfig) else None)
            fix = "remove its extensions" if kept_out.remedy is None else f"{kept_out.remedy}, or remove its extensions"
            raise ValueError(f"{path}.extensions[{name}]: {kept_out.cause}, so the server would not start; {fix}")


def _kept_out_by(manifest: Manifest, name: str, own: str | None) -> KeptOut:
    """What keeps the unbound tool ``name`` out and what lets it in; ``own`` is the ``tools`` entry extending it."""
    server = _server_of(manifest, name)
    if server is not None:
        path = f"mcp[{server.title}]"
        excluded, lacking = ([], path) if server.include else ([path], None)
    else:
        excluded = [f"tools[{entry.title}]" for entry in manifest.tools if not entry.include and name in entry.exclude]
        if name in manifest.api_tools.exclude:
            excluded.append("api_tools")
        lacking = own
    if excluded:
        return KeptOut(f"the tool is on the exclude list of {' and '.join(excluded)}", "take it off that list")
    if lacking is not None:
        return KeptOut(f"the include list of {lacking} does not name the tool", "add it to that list")
    return KeptOut("no entry of the manifest binds the tool", "bind it in an entry")
