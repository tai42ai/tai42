"""The one way a process enters a session's namespaces: the holder's, proven its, and left with no capability.

The holder's four namespace files are opened first and its identity read after: a holder that stands
at the read stood at the open, so the files are its own and never those of a process that took its
pid. The command then runs under ``nsenter``, over those descriptors, and ``setpriv``, which leaves it
no capability and no way to gain one.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from tai42_contract.sandbox import SandboxError

from tai42_sandbox_local.computes import RecordedHolder

# Each namespace ``nsenter`` joins: its option, and its file under ``/proc/<pid>/ns``.
_NAMESPACES = (("user", "user"), ("net", "net"), ("mount", "mnt"), ("pid", "pid"))


@dataclass(frozen=True)
class NamespaceFiles:
    """The holder's namespace files, open in this process, in the order of :data:`_NAMESPACES`."""

    descriptors: tuple[int, ...]


@dataclass(frozen=True)
class NamespaceEntry:
    """How a process enters the namespaces of the session ``session``: its holder, and the host's two tools."""

    session: str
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
                raise SandboxError(f"the namespaces of session {self.session} cannot be opened: {exc}") from exc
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

    def _gone(self) -> SandboxError:
        return SandboxError(f"the namespace holder of session {self.session} is gone")


def _open_namespace(opened: ExitStack, path: str) -> int:
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    opened.callback(os.close, descriptor)
    return descriptor
