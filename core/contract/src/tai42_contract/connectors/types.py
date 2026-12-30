"""The custom connector: its record, and the registry of the types a record is of.

A type says how a custom connector's server is reached and what its definition holds. A reader
asks the registry for a record's type and names none itself, so a new type is one more
registered declaration.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorLines
from tai42_contract.ownership.kinds import KindNoun, OwnedKind, OwnershipLevel
from tai42_contract.ownership.record import OwnedRecord
from tai42_contract.plugins.field_validation import check_one_line

#: The owned kind of a custom connector, a team thing.
CUSTOM_CONNECTOR_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="connectors", feature="connectors", noun=KindNoun(one="connector", many="connectors")
)


# --- The credential a person gives to connect ------------------------------


class NoCredential(BaseModel):
    """A person gives nothing to connect."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["none"] = "none"


class OAuthCredential(BaseModel):
    """A person signs in at the server's sign-in service, as discovery found it.

    ``registration_published`` is whether the service publishes a registration endpoint and
    ``client_document_accepted`` whether it accepts a client-identity document.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["oauth"] = "oauth"
    issuer: str
    resource: str
    scopes: list[str]
    registration_published: bool
    client_document_accepted: bool


class FormCredentialField(BaseModel):
    """One value a person enters: ``name`` is the header or the variable it is sent as.

    ``prefix`` is the text put before the value as sent. A field that is not ``secret`` is shown on
    the connection's row.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    label: str = Field(min_length=1)
    secret: bool = True
    required: bool = True
    prefix: str = ""


class FormCredential(BaseModel):
    """A person enters a value for each of the declared ``fields``."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["form"] = "form"
    fields: list[FormCredentialField]

    @field_validator("fields")
    @classmethod
    def _check_fields(cls, value: list[FormCredentialField]) -> list[FormCredentialField]:
        if not value:
            raise ValueError("a form credential declares at least one field")
        seen: set[str] = set()
        for field in value:
            if field.name in seen:
                raise ValueError(f"field {field.name} is declared twice")
            seen.add(field.name)
        return value


#: What a person gives to connect, as the record keeps it; it holds no secret.
CustomCredential = Annotated[NoCredential | OAuthCredential | FormCredential, Field(discriminator="kind")]


# --- The record ------------------------------------------------------------


class CustomConnectorRecord(OwnedRecord):
    """One custom connector; it holds no secret.

    ``name`` is the prefix its tools are served under. ``definition`` holds a value per field of its
    ``type``. ``prepared`` are the files the launch's ``prepare`` kept, by their path. ``sandbox_profile``
    names the profile a ``sandbox`` launch's session is made from, ``None`` for the deployment's default.
    ``session_ttl_seconds`` is how long a connection made with it lives without being used, ``None`` for the
    installation's value.
    """

    ownership_kind: ClassVar[OwnedKind] = CUSTOM_CONNECTOR_KIND
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    name: str
    display_name: str
    description: str = ""
    category: str = "other"
    type: str
    definition: dict[str, Any]
    credential: CustomCredential
    prepared: dict[str, str] = Field(default_factory=dict)
    sandbox_profile: str | None = None
    session_ttl_seconds: int | None = Field(default=None, gt=0)
    created_at: datetime
    updated_at: datetime

    @field_validator("display_name")
    @classmethod
    def _check_display_name(cls, value: str) -> str:
        return check_one_line(value, field="display_name")

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str) -> str:
        return check_one_line(value) if value else value


# --- The type --------------------------------------------------------------

#: What a definition field holds: ``url`` the address of the server, the one field a sign-in is
#: discovered from; ``text`` one line; ``lines`` a list of lines; ``pairs`` values by name; ``code`` one
#: source text; ``connectors`` ids of connectors and ``variables`` names of variables, whose values in
#: the record owner's reach a ``session: owner`` server gets.
DefinitionFieldKind = Literal["url", "text", "lines", "pairs", "code", "connectors", "variables"]


class DefinitionField(BaseModel):
    """One field of a type's definition: ``field`` is its key there, ``label`` and ``help`` what a person reads.

    ``language`` is the language of a ``code`` field. ``example`` is the value a new connector's field
    starts from. ``ends_connections``: a connection's credential is given for the field's value, so an
    edit of it ends the connector's connections. ``starts``: on a ``listing: write`` type, the owner's
    write of the field starts the server and lists it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    label: str
    kind: DefinitionFieldKind
    language: str | None = None
    required: bool
    help: str = ""
    example: str | list[str] | dict[str, str] | None = None
    ends_connections: bool = False
    starts: bool = False


class CredentialRule(BaseModel):
    """What a type lets a record's credential be: its ``kinds`` and, for a ``form``, its fields' rule.

    ``field_name`` is the pattern the whole of a field's ``name`` matches, ``None`` on a type that takes
    no ``form``; ``prefix`` whether a field may declare one.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kinds: tuple[Literal["none", "oauth", "form"], ...] = Field(min_length=1)
    field_name: str | None = None
    prefix: bool = False


class ConnectorTypeFacts(BaseModel):
    """What a type declares of itself, as every screen, command and check reads it.

    - ``launch``: where the server runs, ``http`` out of the deployment or in a ``sandbox``.
    - ``session``: on a ``sandbox`` launch, whose session the server runs in: the ``connection`` owner's,
      or the record ``owner``'s whoever calls.
    - ``runs_as``: whether a record may name a key of its owner's to run as.
    - ``lines``: a ``sandbox`` launch's own copy. A line names the record's owner by
      :data:`OWNER_DISPLAY_NAME`, which :func:`lines_for_owner` fills.
    - ``listing``: what lists the server's tools: a person's ``connect``, or the owner's ``write`` of the record.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    label: str
    description: str
    launch: Literal["http", "sandbox"]
    session: Literal["connection", "owner"] = "connection"
    runs_as: Literal["none", "optional"] = "none"
    lines: ConnectorLines = Field(default_factory=ConnectorLines)
    listing: Literal["connect", "write"] = "connect"
    definition: tuple[DefinitionField, ...]
    credential: CredentialRule


class ConnectorType(ConnectorTypeFacts):
    """A type as it is registered: its facts, and ``compile``, which reads a record of it as a connector."""

    compile: Callable[[CustomConnectorRecord], ConnectorDescriptor]


#: Stands in a type's ``lines`` for the display name of the record's owner, which a record does not hold.
OWNER_DISPLAY_NAME: Final = "<owner display name>"


def lines_for_owner(lines: ConnectorLines, display_name: str) -> ConnectorLines:
    """``lines`` with the owner's ``display_name`` in place of :data:`OWNER_DISPLAY_NAME`."""
    return ConnectorLines(
        about=lines.about and lines.about.replace(OWNER_DISPLAY_NAME, display_name),
        connect=lines.connect and lines.connect.replace(OWNER_DISPLAY_NAME, display_name),
    )


# --- The registry ----------------------------------------------------------

_CONNECTOR_TYPES: dict[str, ConnectorType] = {}


def register_connector_type(connector_type: ConnectorType) -> None:
    """Register ``connector_type`` under its ``id``; an id already registered raises ``ValueError``."""
    if connector_type.id in _CONNECTOR_TYPES:
        raise ValueError(f"connector type {connector_type.id!r} already registered")
    _CONNECTOR_TYPES[connector_type.id] = connector_type


def get_connector_type(type_id: str) -> ConnectorType | None:
    """The type registered under ``type_id``, or ``None`` when none is."""
    return _CONNECTOR_TYPES.get(type_id)


def connector_types() -> tuple[ConnectorType, ...]:
    """Every registered type, in the order they were registered."""
    return tuple(_CONNECTOR_TYPES.values())


__all__ = [
    "CUSTOM_CONNECTOR_KIND",
    "OWNER_DISPLAY_NAME",
    "ConnectorType",
    "ConnectorTypeFacts",
    "CredentialRule",
    "CustomConnectorRecord",
    "CustomCredential",
    "DefinitionField",
    "DefinitionFieldKind",
    "FormCredential",
    "FormCredentialField",
    "NoCredential",
    "OAuthCredential",
    "connector_types",
    "get_connector_type",
    "lines_for_owner",
    "register_connector_type",
]
