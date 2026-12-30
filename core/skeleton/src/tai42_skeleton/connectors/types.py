"""The custom connector types the platform ships: an MCP server by URL, one by command, and a code tool in Python.

Importing the module registers them in the contract's type registry.
"""

from __future__ import annotations

from typing import Final

from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorLines, McpServerDescriptor
from tai42_contract.connectors.types import (
    OWNER_DISPLAY_NAME,
    ConnectorType,
    CredentialRule,
    CustomConnectorRecord,
    DefinitionField,
    register_connector_type,
)

from tai42_skeleton.code_tools.type import CODE_PYTHON
from tai42_skeleton.connectors.custom.descriptor import custom_descriptor

_COMMAND_LINES: Final = ConnectorLines(
    about=(
        "Runs in a sandbox: yours for your own connection, its owner's for a shared one, beside every other "
        "server that person runs under its sandbox profile: their connections' command servers and the MCP "
        "servers they own."
    ),
    connect=(
        f"This server is {OWNER_DISPLAY_NAME}'s MCP server. It runs in your sandbox beside every other server "
        "you run under its sandbox profile — your connections' command servers and the MCP servers you own — "
        "reading what they read, their credentials and the disks, as they read its; it receives the credential "
        "you enter."
    ),
)


def _compile_url(record: CustomConnectorRecord) -> ConnectorDescriptor:
    server = McpServerDescriptor(
        type="http", url=record.definition["url"], extra_headers=record.definition.get("headers", {})
    )
    return custom_descriptor(record, server, ConnectorLines())


def _compile_command(record: CustomConnectorRecord) -> ConnectorDescriptor:
    server = McpServerDescriptor(
        type="sandbox",
        command=record.definition["command"],
        args=record.definition.get("args", []),
        env=record.definition.get("env", {}),
    )
    return custom_descriptor(record, server, _COMMAND_LINES)


MCP_URL: Final = ConnectorType(
    id="mcp-url",
    label="MCP server by URL",
    description="A server you reach over https. Sign in, a key, or no credential.",
    launch="http",
    definition=(
        DefinitionField(
            field="url",
            label="URL",
            kind="url",
            required=True,
            help="The server's MCP endpoint.",
            ends_connections=True,
        ),
        DefinitionField(
            field="headers",
            label="Headers",
            kind="pairs",
            required=False,
            help="Sent on every request, the same for everyone who connects.",
        ),
    ),
    credential=CredentialRule(kinds=("none", "oauth", "form"), field_name="^[A-Za-z][A-Za-z0-9-]*$", prefix=True),
    compile=_compile_url,
)

MCP_COMMAND: Final = ConnectorType(
    id="mcp-command",
    label="MCP server by command",
    description=("An MCP server the platform runs for you in your sandbox, such as a package started with uvx or npx."),
    launch="sandbox",
    lines=_COMMAND_LINES,
    definition=(
        DefinitionField(
            field="command",
            label="Command",
            kind="text",
            required=True,
            help="One word on the image's path: uvx, npx or a command the image holds.",
            ends_connections=True,
        ),
        DefinitionField(
            field="args", label="Arguments", kind="lines", required=False, help="One per line.", ends_connections=True
        ),
        DefinitionField(
            field="env",
            label="Environment",
            kind="pairs",
            required=False,
            help="Static values, NAME: value, beside each person's credential fields.",
            ends_connections=True,
        ),
    ),
    credential=CredentialRule(kinds=("none", "form"), field_name="^[A-Z][A-Z0-9_]*$"),
    compile=_compile_command,
)

register_connector_type(MCP_URL)
register_connector_type(MCP_COMMAND)
register_connector_type(CODE_PYTHON)
