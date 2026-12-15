"""Commands run in the session, and the writes under its home, which the sandbox's file verbs never reach.

Each write is a command of its own, run through the handle the caller gives; one that fails raises
``SessionCommandError``. A failure of the sandbox's own, the exec's deadline among them, raises as the sandbox
raised it.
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

from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult, SessionSandbox

from tai42_agents.claude_code.declaration import ENGINE_HOME, HOME_PATH
from tai42_agents.claude_code.engine.commands import ENGINE_COMMAND, WORKSPACE_VARIABLE, Command


class SessionCommandError(Exception):
    """A command run in the session ended with a non-zero exit."""


async def run_session_command(
    sandbox: SessionSandbox, argv: Sequence[str], *, stdin: bytes | None = None, timeout_seconds: float
) -> None:
    """Run ``argv`` in the session to its end, with ``stdin`` as its input."""
    result = await sandbox.exec(argv, env={"HOME": SecretStr(HOME_PATH)}, stdin=stdin, timeout_seconds=timeout_seconds)
    if result.exit_code != 0:
        raise SessionCommandError(f"{shlex.join(argv)} failed ({result.exit_code}): {result.stderr.strip()}")


async def run_engine_command(
    sandbox: SessionSandbox, command: Command, *, stdin: bytes | None = None, timeout_seconds: float
) -> ExecResult:
    """Run a command of the engine's code, written before by ``write_engine_code``, to its end, whatever its exit."""
    return await sandbox.exec(
        [*ENGINE_COMMAND, command],
        cwd=ENGINE_HOME,
        env={"HOME": SecretStr(HOME_PATH), WORKSPACE_VARIABLE: SecretStr(sandbox.workspace_path)},
        stdin=stdin,
        timeout_seconds=timeout_seconds,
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


async def write_engine_code(sandbox: SessionSandbox, *, timeout_seconds: float) -> None:
    """Write the engine's modules, as the installed package ships them, into the engine's home."""
    shipped = files("tai42_agents.claude_code").joinpath("engine")
    modules = {
        entry.name: entry.read_bytes() for entry in shipped.iterdir() if entry.is_file() and entry.name.endswith(".py")
    }
    await write_home_tree(sandbox, f"{ENGINE_HOME}/engine", modules, timeout_seconds=timeout_seconds)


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
            tar.addfile(member, io.BytesIO(data))
    return stream.getvalue()
