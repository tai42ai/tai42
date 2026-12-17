"""The prepared environments of the host: a directory per cache key, and the commands that fill it.

A key's environment is the directory ``<root>/.tai-env/<digest>``, named by the key's digest, which a
session's root mounts read-only at its own path: a path ``PATH`` carries, as the key's ``:`` is not.
It is filled in a preparation namespace, a compute of its own under ``<root>/.tai-prepare``, by the
kit's materialisation commands, each entered as a session's exec is. What stands under a key's name —
its directory and the preparation computes of the key — is removed as one act, by whoever holds the
key's claim.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Sequence
from pathlib import Path

from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import ClaimRenewal, EnvironmentMarkers, ListedEnvironment
from tai42_kit.sandbox.environment import MaterialisationCommand
from tai42_kit.sandbox.host_tree_removal import remove_host_tree

from tai42_sandbox_local.computes import HostComputes
from tai42_sandbox_local.namespace_entry import NamespaceEntry

_ENVIRONMENTS_SUBDIR = ".tai-env"

_DIGEST_ALGORITHM = "sha256"
_DIGEST = re.compile(r"[0-9a-f]{64}")


class HostEnvironments:
    """The prepared environments under one root of the host, which every worker on it shares."""

    def __init__(self, root: Path) -> None:
        """Bind ``root``, resolved as :class:`~tai42_sandbox_local.computes.HostComputes` resolves it."""
        self._directories = root.resolve() / _ENVIRONMENTS_SUBDIR
        self._computes = HostComputes(root)

    def directory(self, cache_key: str) -> Path:
        """The directory of the environment of ``cache_key``; a key that is no digest is refused."""
        algorithm, _, digest = cache_key.partition(":")
        if algorithm != _DIGEST_ALGORITHM or not _DIGEST.fullmatch(digest):
            raise SandboxError(f"a prepared environment's key is a {_DIGEST_ALGORITHM} digest, not {cache_key!r}")
        return self._directories / digest

    def make(self, cache_key: str) -> Path:
        """Make the empty directory of the environment of ``cache_key`` and return it."""
        directory = self.directory(cache_key)
        try:
            os.makedirs(self._directories, exist_ok=True)
            os.mkdir(directory)
        except OSError as exc:
            raise SandboxError(f"the prepared environment's directory {directory} cannot be made: {exc}") from exc
        return directory

    def stand(self, cache_key: str) -> bool:
        """Whether anything stands under the name of ``cache_key``: its directory, or a preparation of the key."""
        return os.path.lexists(self.directory(cache_key)) or self._computes.stand_on(_markers(cache_key))

    async def remove(self, cache_key: str) -> list[Path]:
        """Remove what stands under the name of ``cache_key``; return what this call removed.

        Every preparation of the key is ended, then the directory removed; one already gone is the removal done.
        """
        removed = await self._computes.end_on(_markers(cache_key))
        directory = self.directory(cache_key)
        try:
            remove_host_tree(directory)
        except FileNotFoundError:
            return removed
        except OSError as exc:
            raise SandboxError(f"the prepared environment's directory {directory} cannot be removed: {exc}") from exc
        return [*removed, directory]

    def listed(self) -> list[ListedEnvironment]:
        """Every environment's directory, as the listing names it."""
        try:
            with os.scandir(self._directories) as entries:
                digests = sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False))
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise SandboxError(f"the prepared environments in {self._directories} cannot be read: {exc}") from exc
        return [ListedEnvironment(cache_key=f"{_DIGEST_ALGORITHM}:{digest}") for digest in digests]


async def materialise(
    entry: NamespaceEntry,
    commands: Sequence[MaterialisationCommand],
    *,
    directory: str,
    path: str,
    renew: ClaimRenewal,
) -> None:
    """Run each of ``commands`` to its end in the namespaces ``entry`` enters, in ``directory``, on ``path``.

    A command runs with its own environment over ``path``. The claim is renewed before each command.
    A command that exits non-zero raises with what it wrote on its stderr; one that cannot be run
    raises as its spawn does. A command still running as the call fails or is cancelled is killed.
    """
    for command in commands:
        await renew()
        process = await entry.spawn(command.argv, cwd=directory, env={"PATH": path, **command.env}, stdin=False)
        stderr = bytearray()
        try:
            while (chunk := await process.next_output()) is not None:
                if chunk.stream == "stderr":
                    stderr += chunk.data
        except BaseException:
            await process.kill()
            raise
        process.release()
        code = process.exit_code()
        if code != 0:
            said = stderr.decode(errors="replace").strip()
            raise SandboxError(f"the prepare's command {shlex.join(command.argv)} exited {code}: {said}")


def _markers(cache_key: str) -> EnvironmentMarkers:
    return EnvironmentMarkers(cache_key=cache_key)
