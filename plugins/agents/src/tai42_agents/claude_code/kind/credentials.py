"""The credentials of a turn: the files the engine reads them from, and the frame that says they are whole.

Each environment variable of the engine is one file of its credentials folder, named as the variable. The values
are the model credential the platform reached, a sign-in connection or the deployment's, and the shared connections.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.providers import ConnectorWay

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.connector import CONNECTOR, FILE_VALUED_KEYS, WAY_PLACINGS, variable_of
from tai42_agents.claude_code.declaration import engine_home
from tai42_agents.claude_code.engine.credentials import CREDENTIALS_DIRECTORY, KEY_FILES_FOLDER
from tai42_agents.claude_code.engine.protocol import ConnectionSignin, CredentialsFrame, SettingSignin
from tai42_agents.claude_code.kind.delivery import Delivery, DeliveryEndedError, EngineGoneError
from tai42_agents.claude_code.kind.home import SessionHome, replace_home_tree
from tai42_agents.claude_code.settings import SIGNIN_FALLBACK_SETTING, ClaudeConnectionEntry, deployment_settings
from tai42_agents.claude_code.template import ClaudeCodeKindSettings


def credentials_home(home: str) -> str:
    """The folder of the engine's home under the session's ``home`` that holds the credential files."""
    return f"{engine_home(home)}/{CREDENTIALS_DIRECTORY}"


class CredentialPlacementError(Exception):
    """A credential the platform handed is none the engine can be given; the text says which, and holds no value."""


class _DeploymentCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")

    way: str
    fields: dict[str, SecretStr]


@dataclass(frozen=True)
class _Placed:
    """The files to write, by their path in the credentials folder, and the variables whose values are secret."""

    files: Mapping[str, bytes]
    secret: Sequence[str]


async def place_credentials(rt: SessionRuntime, delivery: Delivery, session_home: SessionHome) -> None:
    """Write the turn's credential files over the last ones, and tell the engine of them, its options composed anew.

    Returns once the engine read the files, or once they are written where no engine is up. Raises
    ``CredentialPlacementError`` with nothing written, ``SessionCommandError``, and ``DeliveryEndedError`` where the
    relays ended and the engine did not.
    """
    seconds = deployment_settings().exec_timeout_seconds
    home = await session_home.read(rt.sandbox, timeout_seconds=seconds)
    signin, model_credential = _model_credential(rt.credentials, home)
    shared = _placed_connections(rt)
    options = compose_options(
        ClaudeCodeKindSettings.of_stored(rt.template.kind_settings), rt.template.kind_folders, home=home
    )
    await replace_home_tree(
        rt.sandbox, credentials_home(home), {**model_credential.files, **shared.files}, timeout_seconds=seconds
    )
    frame = CredentialsFrame(
        id=uuid4().hex, signin=signin, secret=[*model_credential.secret, *shared.secret], options=options
    )
    try:
        await delivery.request(frame)
    except DeliveryEndedError as ended:
        # The files are there for the next engine, which is told of them at its own turn.
        if not isinstance(ended.cause, EngineGoneError):
            raise


def _model_credential(
    credentials: Mapping[str, SecretStr | ResolvedConnection], home: str
) -> tuple[ConnectionSignin | SettingSignin, _Placed]:
    """The one model credential the platform reached: what the engine is told of it, and what is placed."""
    connection = credentials.get(CONNECTOR.id)
    if isinstance(connection, ResolvedConnection):
        source = f"connection {connection.id}"
        way = _way(source, connection.way)
        return ConnectionSignin(way=way.id, label=way.label), _placed_way(
            source, way, connection.credential.fields, home
        )
    value = credentials.get(SIGNIN_FALLBACK_SETTING)
    if not isinstance(value, SecretStr):
        raise CredentialPlacementError(
            f"no model credential was handed: neither connector {CONNECTOR.id} nor {SIGNIN_FALLBACK_SETTING}"
        )
    try:
        deployment = _DeploymentCredential.model_validate_json(value.get_secret_value())
    except ValidationError:
        # The refusal quotes the value.
        raise CredentialPlacementError(f"{SIGNIN_FALLBACK_SETTING} must be an object {{way, fields}}") from None
    way = _way(SIGNIN_FALLBACK_SETTING, deployment.way)
    return (
        SettingSignin(setting=SIGNIN_FALLBACK_SETTING),
        _placed_way(SIGNIN_FALLBACK_SETTING, way, deployment.fields, home),
    )


def _way(source: str, way_id: str) -> ConnectorWay:
    way = CONNECTOR.way(way_id)
    if way is None:
        ways = ", ".join(declared.id for declared in CONNECTOR.ways)
        raise CredentialPlacementError(f"{source}: no way {way_id}; the ways are {ways}")
    return way


def _placed_way(source: str, way: ConnectorWay, fields: Mapping[str, SecretStr], home: str) -> _Placed:
    """The files of ``way``: each field that holds a value, and the variables the way places beside them."""
    declared = {field.key: field for field in way.credential.fields}
    values = {key: value.get_secret_value() for key, value in fields.items() if value.get_secret_value()}
    for key in fields:
        if key not in declared:
            raise CredentialPlacementError(f"{source}: {key} is not a field of way {way.id}")
    files = {name: value.encode() for name, value in WAY_PLACINGS[way.id].placed(values).items()}
    for key, value in values.items():
        variable = variable_of(key)
        if key in FILE_VALUED_KEYS:
            key_file = f"{KEY_FILES_FOLDER}/{variable}"
            files[key_file] = value.encode()
            files[variable] = f"{credentials_home(home)}/{key_file}".encode()
        else:
            files[variable] = value.encode()
    return _Placed(files, [variable_of(key) for key in values if declared[key].secret])


def _placed_connections(rt: SessionRuntime) -> _Placed:
    """The file of each shared connection the platform handed with the turn's entries, every one of them secret."""
    files: dict[str, bytes] = {}
    # The platform hands the kind's own entries, each with its shared connection among the credentials.
    for entry in cast("Sequence[ClaudeConnectionEntry]", rt.connection_entries):
        connection = cast("ResolvedConnection", rt.credentials[entry.connection_id])
        files[entry.env] = _single_value(connection, entry.env).encode()
    return _Placed(files, list(files))


def _single_value(connection: ResolvedConnection, env: str) -> str:
    credential = connection.credential
    held = [credential.access_token, *credential.fields.values()]
    values = [value.get_secret_value() for value in held if value is not None and value.get_secret_value()]
    if len(values) != 1:
        raise CredentialPlacementError(f"connection {connection.id} holds {len(values)} values; env {env} is given one")
    return values[0]


__all__ = ["CredentialPlacementError", "credentials_home", "place_credentials"]
