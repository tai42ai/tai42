"""The clean-env rule: what a kind hands its engine is what it placed for this turn, and nothing of the host's.

A kind places the turn's credentials through the exec channel — an exec's ``env`` overlay built
here from ``rt.credentials`` alone, or a file under the session's home — never the workspace,
never a command line, never the create-time env. Nothing here reads the process environment.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Final

from pydantic import SecretStr
from tai42_contract.connectors.models import ResolvedConnection

#: The error code of a turn whose credentials did not resolve.
CREDENTIAL_UNRESOLVED: Final = "credential_unresolved"

#: The workspace's mount, where no credential is ever written.
WORKSPACE_ROOT: Final = PurePosixPath("/workspace")

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class CredentialUnresolvedError(Exception):
    """A credential a turn needs did not resolve: the sign-in order ran out, or a connection carries no secret."""


def connection_secret(connection: ResolvedConnection) -> SecretStr:
    """The secret an engine is handed for ``connection``: its access token."""
    token = connection.credential.access_token
    if token is None:
        raise CredentialUnresolvedError(f"connection {connection.id} carries no access token")
    return token


def placed_env(
    credentials: Mapping[str, SecretStr | ResolvedConnection], names: Mapping[str, str]
) -> dict[str, SecretStr]:
    """The exec ``env`` overlay of the credentials ``names`` maps (credential key → variable name), and nothing more.

    A key ``credentials`` does not hold, or a variable name that is no environment name, is refused.
    """
    overlay: dict[str, SecretStr] = {}
    for key, variable in names.items():
        if _ENV_NAME.fullmatch(variable) is None:
            raise ValueError(f"{variable!r} is not an environment variable name")
        value = credentials.get(key)
        if value is None:
            raise CredentialUnresolvedError(f"credential {key} was not resolved for this turn")
        overlay[variable] = connection_secret(value) if isinstance(value, ResolvedConnection) else value
    return overlay


def home_credential_path(home_path: str, name: str) -> str:
    """The path of a credential file ``name`` under the session's home; out of the home or in the workspace, refused."""
    home = PurePosixPath(home_path)
    if not home.is_absolute() or home == WORKSPACE_ROOT or WORKSPACE_ROOT in home.parents:
        raise ValueError(f"credential files live under the home, never at {home_path}")
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError(f"credential file {name!r} leaves the home")
    return str(home / relative)


__all__ = [
    "CREDENTIAL_UNRESOLVED",
    "WORKSPACE_ROOT",
    "CredentialUnresolvedError",
    "connection_secret",
    "home_credential_path",
    "placed_env",
]
