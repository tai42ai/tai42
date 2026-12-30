"""The command servers under test, each running a script of this directory with this interpreter."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent
from pydantic import SecretStr
from tai42_contract.connectors.providers import LaunchPrepare, McpServerDescriptor

from tai42_skeleton.connectors.command_server.asking import CommandServer, ConnectionAsking, OwnerAsking

WRITTEN = datetime(2026, 1, 1, tzinfo=UTC)


def command_server(
    title: str = "acme",
    *arguments: str,
    files: Mapping[str, str] | None = None,
    prepare: LaunchPrepare | None = None,
    owner: str = "carol",
    profile: str | None = None,
    script: str = "_line_server.py",
    call_timeout_seconds: float = 300.0,
    probe_timeout_seconds: float = 15.0,
) -> CommandServer:
    """The server ``title`` of ``owner``'s connector Acme, running ``script`` of this directory."""
    return CommandServer(
        title=title,
        connector_id=title,
        type_id="mcp-command",
        display_name="Acme",
        owner=owner,
        launch=McpServerDescriptor(
            type="sandbox",
            command=sys.executable,
            args=[str(Path(__file__).with_name(script)), *arguments],
            env={"LAUNCHED": "launch", "GIVEN": "launch"},
            files=dict(files or {}),
            prepare=prepare,
        ),
        profile=profile,
        call_timeout_seconds=call_timeout_seconds,
        probe_timeout_seconds=probe_timeout_seconds,
    )


def connection_asking(server: CommandServer | None = None, **fields: Any) -> ConnectionAsking:
    """``server`` asked with alice's connection."""
    given: dict[str, Any] = {
        "person": "alice",
        "connection_id": "c-1",
        "credential_written_at": WRITTEN,
        "env": {"GIVEN": SecretStr("alice's")},
        **fields,
    }
    return ConnectionAsking(server=server or command_server(), **given)


def owner_asking(server: CommandServer | None = None, **fields: Any) -> OwnerAsking:
    """``server`` asked in its owner's session."""
    return OwnerAsking(server=server or command_server(), listed_at=WRITTEN, **fields)


def answered(result: CallToolResult) -> dict[str, Any]:
    """What ``_line_server.py`` answered a call with."""
    content = result.content[0]
    assert isinstance(content, TextContent)
    return json.loads(content.text)
