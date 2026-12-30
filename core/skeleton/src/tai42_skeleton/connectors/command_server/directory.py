"""A server process's directory in its session's workspace, and the places beside it that hold what a start puts there.

A place holds one set of files and is named by their content. It appears whole and is never written
again, so starts of different files share none, on one worker or on many.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import uuid
from collections.abc import Mapping, Sequence

from tai42_contract.sandbox import SandboxError, SandboxFileNotFoundError, SessionSandbox

logger = logging.getLogger(__name__)


def server_directory(type_id: str, connector_id: str) -> str:
    """The workspace directory the connector's server process runs in."""
    return posixpath.join(type_id, connector_id)


def content_digest(value: Mapping[str, object]) -> str:
    """The sha256 of ``value`` as JSON, its keys in order."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def fill_directory(
    session: SessionSandbox, directory: str, files: Mapping[str, str], *, timeout_seconds: float
) -> None:
    """Make ``directory`` where there is none and put ``files`` in it, by their path there.

    ``timeout_seconds`` bounds the directory's making.
    """
    # Made by the session's own user, so the server process can write in it.
    made = await session.exec(["mkdir", "-p", directory], timeout_seconds=timeout_seconds)
    if made.exit_code != 0:
        raise SandboxError(f"the directory {directory} could not be made: {made.stderr.strip()}")
    for name, text in files.items():
        await session.put_file(posixpath.join(directory, name), text.encode())


async def remove_directory(session: SessionSandbox, directory: str, *, timeout_seconds: float) -> None:
    """Remove ``directory``; one that cannot be raises :class:`SandboxError`."""
    removed = await session.exec(["rm", "-rf", directory], timeout_seconds=timeout_seconds)
    if removed.exit_code != 0:
        said = removed.stderr.strip() or f"status {removed.exit_code}"
        raise SandboxError(f"the directory {directory} was not removed: {said}")


async def remove_directory_logged(session: SessionSandbox, directory: str, *, timeout_seconds: float) -> None:
    """Remove ``directory``; one that cannot be is logged and left, since no start reads it."""
    try:
        await remove_directory(session, directory, timeout_seconds=timeout_seconds)
    except SandboxError as exc:
        logger.warning("command server: the directory %s is left: %s", directory, exc)


async def place_files(
    session: SessionSandbox, directory: str, kind: str, files: Mapping[str, str], *, timeout_seconds: float
) -> dict[str, str]:
    """Have ``files`` in their place beside ``directory``; each file's absolute path in the session, by its path there.

    The place is ``<directory>.<kind>-<digest>``, beside the directory the program writes in and never under it;
    no files have none. ``timeout_seconds`` bounds each command run.
    """
    if not files:
        return {}
    place = f"{directory}.{kind}-{content_digest(files)}"
    if not await _stands(session, place):
        await _publish(session, place, files, timeout_seconds=timeout_seconds)
    return {path: posixpath.join(session.workspace_path, place, path) for path in files}


async def _stands(session: SessionSandbox, place: str) -> bool:
    try:
        await session.list_dir(place)
    except SandboxFileNotFoundError:
        return False
    return True


async def _publish(session: SessionSandbox, place: str, files: Mapping[str, str], *, timeout_seconds: float) -> None:
    """Fill a directory of this start's own and rename it to ``place``, unless another start's stands there by then."""
    filled = f"{place}.{uuid.uuid4().hex}"
    await fill_directory(session, filled, files, timeout_seconds=timeout_seconds)
    # Without -T a place that stands would take the directory in.
    moved = await session.exec(["mv", "-T", filled, place], timeout_seconds=timeout_seconds)
    if moved.exit_code == 0:
        return
    if not await _stands(session, place):
        raise SandboxError(f"the directory {place} could not be made: {moved.stderr.strip()}")
    await remove_directory_logged(session, filled, timeout_seconds=timeout_seconds)


def placed_arguments(arguments: Sequence[str], placed: Mapping[str, str]) -> list[str]:
    """``arguments`` with each that names a file of ``placed`` by its path in the set as the file's absolute path."""
    return [placed.get(argument, argument) for argument in arguments]
