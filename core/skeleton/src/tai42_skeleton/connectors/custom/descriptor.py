"""A custom connector's record as a connector: its one sub-service, and its one way by the credential it declares."""

from __future__ import annotations

from typing import Final, Literal

from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorDescriptor,
    ConnectorLines,
    ConnectorWay,
    McpServerDescriptor,
    OAuthSignIn,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_contract.connectors.types import (
    CustomConnectorRecord,
    CustomCredential,
    FormCredentialField,
    NoCredential,
    OAuthCredential,
)

#: The one sub-service of a custom connector.
SUB_SERVICE_ID: Final = "default"


def _field_spec(field: FormCredentialField, target: Literal["env", "header"]) -> ConfigFieldSpec:
    return ConfigFieldSpec(
        key=field.name.lower().replace("-", "_"),
        label=field.label,
        target=target,
        name=field.name,
        prefix=field.prefix,
        required=field.required,
        secret=field.secret,
    )


def _way(credential: CustomCredential, target: Literal["env", "header"]) -> ConnectorWay:
    """The one way of a connector whose maker declared ``credential``, its values sent at ``target``."""
    if isinstance(credential, NoCredential):
        return ConnectorWay(id="connect", label="Connect", credential=WayCredential(kind="none"))
    if isinstance(credential, OAuthCredential):
        return ConnectorWay(id="signin", label="Sign in", credential=WayCredential(kind="oauth", oauth=OAuthSignIn()))
    return ConnectorWay(
        id="credentials",
        label="Enter credentials",
        credential=WayCredential(kind="form", fields=[_field_spec(field, target) for field in credential.fields]),
    )


def custom_descriptor(
    record: CustomConnectorRecord, server: McpServerDescriptor, lines: ConnectorLines
) -> ConnectorDescriptor:
    """``record`` as a connector reached at ``server``, its credential sent where that launch takes one."""
    return ConnectorDescriptor(
        id=record.connector_id,
        category=record.category,
        ways=[_way(record.credential, "header" if server.type == "http" else "env")],
        sub_services={
            SUB_SERVICE_ID: SubServiceDescriptor(id=SUB_SERVICE_ID, display_name=record.display_name, mcp_server=server)
        },
        lines=lines,
    )


__all__ = ["SUB_SERVICE_ID", "custom_descriptor"]
