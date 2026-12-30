"""The timeouts and the schema depth in force for one MCP server: its own where set, else the installation's."""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.manifest import MCPServerOwnSettings
from tai42_kit.settings import own_model_of, own_over

from tai42_skeleton.settings.cache import mcp_probe_timeout
from tai42_skeleton.settings.mcp_settings import MCPDispatchSettings, mcp_dispatch_settings


class _DispatchOwn(own_model_of(MCPDispatchSettings)):
    """A server's own values over the dispatch settings."""


_DISPATCH_FIELDS = set(_DispatchOwn.model_fields)


@dataclass(frozen=True)
class EntrySettings:
    """The values in force for one MCP server."""

    call_timeout_seconds: float
    probe_timeout_seconds: float
    schema_max_depth: int


def entry_settings(entry: MCPServerOwnSettings | None) -> EntrySettings:
    """The values in force for the server of ``entry``; ``None``, a server with no entry yet, has the installation's."""
    own = None if entry is None else _DispatchOwn.model_validate(entry.model_dump(include=_DISPATCH_FIELDS))
    dispatch = own_over(mcp_dispatch_settings(), own)
    probe = None if entry is None else entry.probe_timeout_seconds
    return EntrySettings(
        call_timeout_seconds=dispatch.call_timeout_seconds,
        probe_timeout_seconds=mcp_probe_timeout() if probe is None else probe,
        schema_max_depth=dispatch.schema_max_depth,
    )
