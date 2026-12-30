"""What a call or a listing of a command server is asked with: the server, and whose session it runs in.

The asker reads every value from the records as they stand at that call and hands them over; the
command server reads no record of a connector or a connection itself.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from pydantic import SecretStr
from tai42_contract.connectors.providers import McpServerDescriptor
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE


@dataclass(frozen=True, kw_only=True)
class CommandServer:
    """One mounted server whose launch is ``sandbox``.

    ``title`` is the server's, ``connector_id`` and ``display_name`` its connector's, ``type_id`` that
    connector's type and ``owner`` the principal its record is owned by. ``profile`` names the sandbox
    profile the record names, ``None`` where it names none. ``call_timeout_seconds`` and
    ``probe_timeout_seconds`` are the ones in force for the server.
    """

    title: str
    connector_id: str
    type_id: str
    display_name: str
    owner: str
    launch: McpServerDescriptor
    profile: str | None
    call_timeout_seconds: float
    probe_timeout_seconds: float

    @property
    def profile_name(self) -> str:
        """The name of the sandbox profile the server runs under."""
        return DEFAULT_SANDBOX_PROFILE if self.profile is None else self.profile


@dataclass(frozen=True, kw_only=True)
class ConnectionAsking:
    """A server run in the session of the person whose connection the call is served.

    ``person`` is the connection's owner, whoever calls. ``access_token`` goes on each call; ``env``
    is the connection's field values by the variable each is sent as, set at the process's launch.
    """

    server: CommandServer
    person: str
    connection_id: str
    credential_written_at: datetime
    access_token: SecretStr | None = None
    env: Mapping[str, SecretStr] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class OwnerAsking:
    """A server run in the session of its record's owner, whoever calls.

    ``prepared`` are the record's prepared files by their path, ``listed_at`` the moment of its kept
    listing, ``connectors`` the ids of the connectors and ``variables`` the names of the variables whose
    values the owner's calls carry. ``runs_as`` is the owner's key the server's own calls of the platform's
    tools run as, ``runs_as_fingerprint`` that key's per-mint identity; ``None`` where the record names no key.
    """

    server: CommandServer
    listed_at: datetime
    prepared: Mapping[str, str] = field(default_factory=dict)
    connectors: Sequence[str] = ()
    variables: Sequence[str] = ()
    runs_as: str | None = None
    runs_as_fingerprint: str | None = None

    @property
    def person(self) -> str:
        """The server's owner."""
        return self.server.owner


type CommandServerAsking = ConnectionAsking | OwnerAsking
