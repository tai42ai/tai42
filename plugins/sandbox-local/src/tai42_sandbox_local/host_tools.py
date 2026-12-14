"""The host tools a session's namespaces are made, entered and confined with."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from tai42_contract.sandbox import SandboxNetwork, SandboxRefusedError

# Where a host keeps the administration tools its users' PATH often leaves out.
_SYSTEM_DIRECTORIES = ("/usr/local/sbin", "/usr/sbin", "/sbin")


@dataclass(frozen=True)
class HostTools:
    """The path of every host tool the provider runs."""

    unshare: str
    nsenter: str
    setpriv: str
    pivot_root: str
    ip: str
    iptables_restore: str
    ip6tables_restore: str
    pasta: str


_COMMANDS = {
    "unshare": "unshare",
    "nsenter": "nsenter",
    "setpriv": "setpriv",
    "pivot_root": "pivot_root",
    "ip": "ip",
    "iptables_restore": "iptables-restore",
    "ip6tables_restore": "ip6tables-restore",
    "pasta": "pasta",
}


def find_host_tools(tier: SandboxNetwork) -> HostTools:
    """Every tool a namespace of ``tier`` needs, on this process's ``PATH`` or the system directories.

    Raises :class:`SandboxRefusedError` naming each one the host lacks.
    """
    places = os.pathsep.join([os.environ.get("PATH", os.defpath), *_SYSTEM_DIRECTORIES])
    found = {field: shutil.which(command, path=places) for field, command in _COMMANDS.items()}
    missing = [_COMMANDS[field] for field, path in found.items() if path is None]
    if missing:
        raise SandboxRefusedError(f"the local provider needs {', '.join(missing)} on the host for the {tier} tier")
    return HostTools(**{field: os.path.abspath(path) for field, path in found.items() if path is not None})
