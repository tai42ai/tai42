"""The proxy the fake sandbox provider gives every command it runs, as a host gives a sandbox its proxy.

``SANDBOX_FAKE_PROXY`` names the proxy's address and ``SANDBOX_FAKE_NO_PROXY`` the hosts a command reaches past it,
comma-separated. A command gets them as ``HTTPS_PROXY``, ``HTTP_PROXY`` and ``NO_PROXY``, which every process it
starts inherits. With no ``SANDBOX_FAKE_PROXY`` a command gets no proxy variable.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Final

from tai42_contract.sandbox import SandboxError

PROXY_SETTING: Final = "SANDBOX_FAKE_PROXY"
NO_PROXY_SETTING: Final = "SANDBOX_FAKE_NO_PROXY"


@dataclass(frozen=True)
class CommandProxy:
    """A proxy's address and the hosts exempt from it."""

    address: str
    exempt: str = ""

    def variables(self) -> dict[str, str]:
        """The proxy variables a command runs with."""
        variables = {"HTTPS_PROXY": self.address, "HTTP_PROXY": self.address}
        if self.exempt:
            variables["NO_PROXY"] = self.exempt
        return variables


def command_proxy_from_env() -> CommandProxy | None:
    """The proxy the settings name, ``None`` where they name none."""
    address = os.environ.get(PROXY_SETTING, "")
    exempt = os.environ.get(NO_PROXY_SETTING, "")
    if not address:
        if exempt:
            raise SandboxError(f"{NO_PROXY_SETTING} is set without {PROXY_SETTING}: it exempts hosts from no proxy")
        return None
    return CommandProxy(address=address, exempt=exempt)


__all__ = ["NO_PROXY_SETTING", "PROXY_SETTING", "CommandProxy", "command_proxy_from_env"]
