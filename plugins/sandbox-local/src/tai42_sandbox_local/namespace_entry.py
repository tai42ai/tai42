"""The one way a process enters a session's namespaces: the holder's, proven its, and left with no capability.

The holder's four namespace files are opened first and its identity read after: a holder that stands
at the read stood at the open, so the files are its own and never those of a process that took its
pid. The command then runs under ``nsenter``, over those descriptors, and ``setpriv``, which leaves it
no capability and no way to gain one, as a :class:`~tai42_kit.sandbox.HostProcess` in its own process
group anchored by the kit.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import HostProcess

from tai42_sandbox_local.computes import RecordedHolder

# Each namespace ``nsenter`` joins: its option, and its file under ``/proc/<pid>/ns``.
_NAMESPACES = (("user", "user"), ("net", "net"), ("mount", "mnt"), ("pid", "pid"))


@dataclass(frozen=True)
class NamespaceFiles:
    """The holder's namespace files, open in this process, in the order of :data:`_NAMESPACES`."""

    descriptors: tuple[int, ...]


@dataclass(frozen=True)
class NamespaceEntry:
    """How a process enters a compute's namespaces: its holder, and the host's two tools.

    ``owner`` names whose namespaces they are, in the words a failure names them by: ``session <id>``.
    """

    owner: str
    holder: RecordedHolder
    nsenter: str
    setpriv: str

    @contextmanager
    def opened(self) -> Iterator[NamespaceFiles]:
        """The holder's namespace files, open until the block ends.

        A holder that is gone, or whose pid another process holds now, raises the session's compute
        gone; a file that cannot be opened while the holder stands raises its own error.
        """
        pid = self.holder.process.pid
        with ExitStack() as opened:
            try:
                descriptors = tuple(_open_namespace(opened, f"/proc/{pid}/ns/{name}") for _option, name in _NAMESPACES)
            except OSError as exc:
                if not self.holder.stands():
                    raise self._gone() from exc
                raise SandboxError(f"the namespaces of {self.owner} cannot be opened: {exc}") from exc
            if not self.holder.stands():
                raise self._gone()
            yield NamespaceFiles(descriptors)

    def command(self, namespaces: NamespaceFiles, *, cwd: str, argv: Sequence[str]) -> list[str]:
        """``argv`` run in the namespaces ``namespaces`` holds open, in the session's directory ``cwd``.

        The command keeps the provider's ids. Only a provider running as root has a bounding set to
        empty: any other ``setpriv`` lacks the capability to, and its command can gain none.
        """
        joined = [
            f"--{option}=/proc/self/fd/{descriptor}"
            for (option, _name), descriptor in zip(_NAMESPACES, namespaces.descriptors, strict=True)
        ]
        bounding = ["--bounding-set=-all"] if os.geteuid() == 0 else []
        return [
            self.nsenter,
            "--preserve-credentials",
            *joined,
            f"--wdns={cwd}",
            "--",
            self.setpriv,
            *bounding,
            "--inh-caps=-all",
            "--ambient-caps=-all",
            "--no-new-privs",
            "--",
            *argv,
        ]

    async def spawn(self, argv: Sequence[str], *, cwd: str, env: Mapping[str, str], stdin: bool) -> HostProcess:
        """Spawn ``argv`` in the namespaces, in their directory ``cwd``, with exactly ``env``.

        A spawn the host refuses raises a typed error naming the tool that enters the namespaces.
        """
        with self.opened() as namespaces:
            command = self.command(namespaces, cwd=cwd, argv=argv)
            try:
                return await HostProcess.spawn(
                    command, cwd="/", env=dict(env), stdin=stdin, pass_fds=namespaces.descriptors
                )
            except (OSError, ValueError) as exc:
                raise SandboxError(f"sandbox exec could not spawn {command[0]!r}: {exc}") from exc

    def _gone(self) -> SandboxError:
        return SandboxError(f"the namespace holder of {self.owner} is gone")


def _open_namespace(opened: ExitStack, path: str) -> int:
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    opened.callback(os.close, descriptor)
    return descriptor
