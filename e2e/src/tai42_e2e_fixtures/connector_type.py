"""A custom connector type beside the platform's own: a server that runs in its maker's session.

The maker writes the server's program and names the connectors and the variables whose values its calls carry,
the maker's own whoever calls; the maker's write of the program lists the server's tools. A stack registers the
type by a ``lifecycle_modules`` row of this module.
"""

from __future__ import annotations

from importlib.resources import files
from typing import Final

from tai42_contract.connectors.providers import (
    ConnectorDescriptor,
    ConnectorLines,
    ConnectorWay,
    McpServerDescriptor,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_contract.connectors.types import (
    OWNER_DISPLAY_NAME,
    ConnectorType,
    CredentialRule,
    CustomConnectorRecord,
    DefinitionField,
    get_connector_type,
    register_connector_type,
)

OWNER_SESSION_TYPE: Final = "e2e-owner-session"

#: A program for the type's ``source`` field, whose one tool answers what its call was given.
OWNER_SESSION_SOURCE: Final = (
    files("tai42_e2e_fixtures").joinpath("owner_session_server.py").read_text(encoding="utf-8")
)

_SUB_SERVICE_ID: Final = "default"
_PROGRAM: Final = "server.py"

_LINES: Final = ConnectorLines(
    about="Runs in its owner's sandbox, whoever calls it.",
    connect=f"This server runs in {OWNER_DISPLAY_NAME}'s sandbox.",
)


def _compile(record: CustomConnectorRecord) -> ConnectorDescriptor:
    server = McpServerDescriptor(
        type="sandbox", command="python3", args=[_PROGRAM], files={_PROGRAM: record.definition["source"]}
    )
    return ConnectorDescriptor(
        id=record.connector_id,
        category=record.category,
        ways=[ConnectorWay(id="connect", label="Connect", credential=WayCredential(kind="none"))],
        sub_services={
            _SUB_SERVICE_ID: SubServiceDescriptor(
                id=_SUB_SERVICE_ID, display_name=record.display_name, mcp_server=server
            )
        },
        lines=_LINES,
    )


OWNER_SESSION: Final = ConnectorType(
    id=OWNER_SESSION_TYPE,
    label="E2E server in its owner's session",
    description="A program that runs in the sandbox of whoever made it.",
    launch="sandbox",
    session="owner",
    runs_as="optional",
    lines=_LINES,
    listing="write",
    definition=(
        DefinitionField(
            field="source",
            label="Program",
            kind="code",
            language="python",
            required=True,
            help="An MCP server over stdio, run with python3.",
            example=OWNER_SESSION_SOURCE,
            starts=True,
        ),
        DefinitionField(field="connectors", label="Connectors", kind="connectors", required=False),
        DefinitionField(field="variables", label="Variables", kind="variables", required=False),
    ),
    credential=CredentialRule(kinds=("none",)),
    compile=_compile,
)

# The registry is the process's, and a reload imports a manifest's module again.
if get_connector_type(OWNER_SESSION_TYPE) is None:
    register_connector_type(OWNER_SESSION)
