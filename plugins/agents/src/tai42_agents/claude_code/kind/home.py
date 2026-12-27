"""Commands run in the session, and the writes under its home, which the sandbox's file verbs never reach.

The home is the ``HOME`` the session's execs hold, read by ``read_session_home``. Each write is a command of its
own, run through the handle the caller gives; one that fails raises ``SessionCommandError``. A failure of the
sandbox's own, the exec's deadline among them, raises as the sandbox raised it.
"""

from __future__ import annotations

import io
import posixpath
import re
import shlex
import tarfile
import time
from collections.abc import Mapping, Sequence
from importlib.resources import files
from typing import Final

from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult, SandboxExecHandle, SessionSandbox

from tai42_agents.claude_code.declaration import engine_home
from tai42_agents.claude_code.engine.commands import ENGINE_COMMAND, WORKSPACE_VARIABLE, Command

_READ_HOME: Final = ("printenv", "HOME")


class SessionCommandError(Exception):
    """A command run in the session ended with a non-zero exit, or the session's exec holds no ``HOME``."""


async def read_session_home(sandbox: SessionSandbox, *, timeout_seconds: float) -> str:
    """The ``HOME`` an exec in the session holds: the home every path of the kind there lies under."""
    result = await sandbox.exec(_READ_HOME, timeout_seconds=timeout_seconds)
    home = result.stdout.removesuffix("\n")
    if result.exit_code != 0 or not home:
        raise SessionCommandError("the session's exec holds no HOME")
    return home


class SessionHome:
    """The session's home as read through one sandbox handle, kept until the handle is another."""

    def __init__(self) -> None:
        """Hold no home read."""
        self._read: tuple[SessionSandbox, str] | None = None

    async def read(self, sandbox: SessionSandbox, *, timeout_seconds: float) -> str:
        """The ``HOME`` of ``sandbox``'s execs, read through it where the home kept was read through another."""
        if self._read is None or self._read[0] is not sandbox:
            self._read = (sandbox, await read_session_home(sandbox, timeout_seconds=timeout_seconds))
        return self._read[1]


async def run_session_command(
    sandbox: SessionSandbox, argv: Sequence[str], *, stdin: bytes | None = None, timeout_seconds: float
) -> None:
    """Run ``argv`` in the session to its end, with ``stdin`` as its input."""
    result = await sandbox.exec(argv, stdin=stdin, timeout_seconds=timeout_seconds)
    if result.exit_code != 0:
        raise SessionCommandError(f"{shlex.join(argv)} failed ({result.exit_code}): {result.stderr.strip()}")


async def run_engine_command(
    sandbox: SessionSandbox,
    home: str,
    command: Command,
    *arguments: str,
    stdin: bytes | None = None,
    timeout_seconds: float,
) -> ExecResult:
    """Run a command of the engine's code, written before by ``write_engine_code``, to its end, whatever its exit."""
    argv, cwd, env = _engine_exec(sandbox, home, command, arguments, {})
    return await sandbox.exec(argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds)


async def start_engine_command(
    sandbox: SessionSandbox,
    home: str,
    command: Command,
    *,
    env: Mapping[str, SecretStr],
    timeout_seconds: float,
) -> SandboxExecHandle:
    """Start a command of the engine's code as an interactive exec, ``env`` in its environment."""
    argv, cwd, held = _engine_exec(sandbox, home, command, (), env)
    return await sandbox.exec_start(argv, cwd=cwd, env=held, timeout_seconds=timeout_seconds)


def _engine_exec(
    sandbox: SessionSandbox,
    home: str,
    command: Command,
    arguments: Sequence[str],
    env: Mapping[str, SecretStr],
) -> tuple[list[str], str, dict[str, SecretStr]]:
    """The argv, the folder and the environment of an engine command; every one is given the workspace's root."""
    return (
        [*ENGINE_COMMAND, command, *arguments],
        engine_home(home),
        {WORKSPACE_VARIABLE: SecretStr(sandbox.workspace_path), **env},
    )


async def write_home_file(sandbox: SessionSandbox, path: str, data: bytes, *, timeout_seconds: float) -> None:
    """Write ``data`` over the file at the absolute ``path``, its directory made where it is missing."""
    command = f"mkdir -p {shlex.quote(posixpath.dirname(path))} && cat > {shlex.quote(path)}"
    await run_session_command(sandbox, ["sh", "-c", command], stdin=data, timeout_seconds=timeout_seconds)


async def write_home_tree(
    sandbox: SessionSandbox, directory: str, tree: Mapping[str, bytes], *, timeout_seconds: float
) -> None:
    """Write each file of ``tree`` over the one at its path under the absolute ``directory``, made where missing."""
    command = _unpack_command(directory)
    await run_session_command(sandbox, ["sh", "-c", command], stdin=_tar_stream(tree), timeout_seconds=timeout_seconds)


async def replace_home_tree(
    sandbox: SessionSandbox, directory: str, tree: Mapping[str, bytes], *, timeout_seconds: float
) -> None:
    """Write ``tree`` as ``write_home_tree`` does, and remove everything else under ``directory``.

    A file of ``tree`` stands at its path throughout, the old one or the new one whole: an engine that runs may read
    it. Each is unpacked in a new folder of ``directory`` and renamed over its path. A write cut short leaves that
    folder, which the next replace removes, as does any removal of ``directory``.
    """
    folders = sorted({folder for path in tree for folder in _folders_of(path)})
    made = [directory, *(f"{directory}/{folder}" for folder in folders)]
    moves = "".join(
        f' && mv -f "$staged"/{shlex.quote(path)} {shlex.quote(f"{directory}/{path}")}' for path in sorted(tree)
    )
    kept = "".join(
        f" ! -path {shlex.quote(_literal_pattern(f'{directory}/{path}'))}" for path in [*folders, *sorted(tree)]
    )
    staging = shlex.quote(f"{directory}/.replacing.XXXXXX")
    command = (
        f'mkdir -p {shlex.join(made)} && staged=$(mktemp -d {staging}) && tar -x -C "$staged"{moves}'
        f" && find {shlex.quote(directory)} -mindepth 1{kept} -delete"
    )
    await run_session_command(sandbox, ["sh", "-c", command], stdin=_tar_stream(tree), timeout_seconds=timeout_seconds)


async def write_engine_code(sandbox: SessionSandbox, home: str, *, timeout_seconds: float) -> None:
    """Write the engine's modules, as the installed package ships them, into the engine's home under ``home``."""
    shipped = files("tai42_agents.claude_code").joinpath("engine")
    modules = {
        entry.name: entry.read_bytes() for entry in shipped.iterdir() if entry.is_file() and entry.name.endswith(".py")
    }
    await write_home_tree(sandbox, f"{engine_home(home)}/engine", modules, timeout_seconds=timeout_seconds)


def _unpack_command(directory: str) -> str:
    quoted = shlex.quote(directory)
    return f"mkdir -p {quoted} && tar -x -C {quoted}"


def _folders_of(path: str) -> list[str]:
    """Each folder ``path`` lies in, under the tree's root."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[: depth + 1]) for depth in range(len(parts))]


def _literal_pattern(path: str) -> str:
    """The pattern of ``find`` that matches ``path`` alone."""
    return re.sub(r"([\\*?\[])", r"\\\1", path)


def _tar_stream(tree: Mapping[str, bytes]) -> bytes:
    # Python reuses a module's compiled file while the source's time and size are unchanged, so the
    # files carry the time of their write: a fixed one would leave an old module running after an upgrade.
    written_at = int(time.time())
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for path, data in sorted(tree.items()):
            member = tarfile.TarInfo(path)
            member.size = len(data)
            member.mtime = written_at
            if data.startswith(b"#!"):
                member.mode = 0o755
            tar.addfile(member, io.BytesIO(data))
    return stream.getvalue()
