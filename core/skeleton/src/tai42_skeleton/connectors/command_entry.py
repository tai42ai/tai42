"""A mounted server whose launch is ``sandbox``, as an MCP entry, and the transport of any entry."""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from tai42_contract.manifest import MCPConfig, MCPTransport, TaiMCPConfig

from tai42_skeleton.manifest.transport import detect_transport


class CommandServerEntry(TaiMCPConfig):
    """A command server among the entries a generation binds.

    Its ``config`` names no transport: the server runs in a person's sandbox session, from
    its connector's record.
    """

    config: MCPConfig = Field(default_factory=MCPConfig)


def entry_transport(config: TaiMCPConfig) -> MCPTransport | Literal["sandbox"]:
    """How a request reaches the server of ``config``: ``sandbox`` for a command server, else its config's transport."""
    return "sandbox" if isinstance(config, CommandServerEntry) else detect_transport(config.config)
