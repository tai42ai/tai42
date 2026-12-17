"""What a ``credentials`` frame placed: the credential files of the engine's home, the sign-in and the options.

The holder writes each environment variable of Claude Code's as one file of ``creds``, named as the variable.
A variable that is the path of a key file has the key itself under ``creds/key-files``, by the same name.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .codec import ProtocolFault, write_down_frame
from .protocol import ConnectionSignin, CredentialsFrame, SettingSignin

CREDENTIALS_DIRECTORY: Final = "creds"
#: A name no variable can bear: the variables' names are identifiers.
KEY_FILES_FOLDER: Final = "key-files"

#: The way of a connection whose credential is the login Claude Code itself keeps: no file holds it.
LOGIN_WAY: Final = "login"


@dataclass(frozen=True, kw_only=True)
class Placement:
    """What one ``credentials`` frame leaves for the next start of Claude Code; two that are equal start it alike."""

    #: The credential variables of Claude Code's environment, by name.
    environment: Mapping[str, str]
    #: The content of each key file, by the variable that holds its path: a new key can stand at an old path.
    keys: Mapping[str, str]
    signin: ConnectionSignin | SettingSignin
    options: Mapping[str, Any]

    @property
    def runs_on_login(self) -> bool:
        """Whether Claude Code runs on the login it keeps itself."""
        return isinstance(self.signin, ConnectionSignin) and self.signin.way == LOGIN_WAY


def read_placement(
    engine_home: Path,
    frame: CredentialsFrame,
    *,
    record_secrets: Callable[[Mapping[str, str]], None] | None,
) -> Placement:
    """Read the files ``frame`` says were written.

    They are read at their frame alone: between two frames the holder may be writing them.

    Args:
        engine_home: The engine's home.
        frame: The frame that says the files are whole, and which of them hold secrets.
        record_secrets: Takes the secret values by name, a key in place of its path, before anything can run
            on them; ``None`` where the kept transcript is not redacted.

    Raises:
        ProtocolFault: ``frame`` names a secret that has no file; nothing is recorded.
    """
    variables = engine_home / CREDENTIALS_DIRECTORY
    environment = _read_files(variables)
    keys = _read_files(variables / KEY_FILES_FOLDER)
    values = environment | keys
    if absent := [name for name in frame.secret if name not in values]:
        fault = f"the credentials frame names secrets that have no file: {', '.join(absent)}"
        raise ProtocolFault(fault, write_down_frame(frame))
    if record_secrets is not None:
        record_secrets({name: values[name] for name in frame.secret})
    return Placement(environment=environment, keys=keys, signin=frame.signin, options=frame.options)


def _read_files(directory: Path) -> dict[str, str]:
    try:
        paths = sorted(directory.iterdir())
    except FileNotFoundError:
        # The holder makes the directory with the first file it writes there.
        return {}
    # Decoded from the bytes: a text read would change a value's line ends. A folder holds no variable: the key
    # files' own, or the one a write of the holder's is unpacked in.
    return {path.name: path.read_bytes().decode() for path in paths if path.is_file()}
