"""A sandbox's network tier: the tier an asked network and a person's network reach give, and its refusals.

Both are read against the deployment ceiling as it is now.
"""

from __future__ import annotations

from tai42_contract.sandbox.models import SandboxNetwork
from tai42_contract.sandbox.policy import network_openness

from tai42_skeleton.app import instance


def _ceiling() -> SandboxNetwork:
    return instance.app.sandboxes.sandbox_policy().egress


def ceiling_refusal(network: SandboxNetwork) -> str | None:
    """Why ``network`` is refused above the deployment ceiling, or ``None`` where the ceiling allows it."""
    ceiling = _ceiling()
    if network_openness(network) > network_openness(ceiling):
        return f"network {network} is above the deployment ceiling {ceiling}"
    return None


def network_refusal(network: SandboxNetwork, reach: str, *, asker: str, person: str) -> str | None:
    """Why ``network`` is refused to a person of ``reach``, or ``None`` where it is allowed.

    ``asker`` names what asks for the network (``agent <name>``) and ``person`` whose reach it is, as a possessive
    (``your``).
    """
    refusal = ceiling_refusal(network)
    if refusal is None and reach == "tools-only" and network != "none":
        return f"{person} network reach is platform tools only; {asker} asks for network {network}"
    return refusal


def opened_network(network: SandboxNetwork | None, reach: str) -> SandboxNetwork:
    """The tier ``network`` opens on under ``reach``: itself, else the most the reach allows."""
    if network is not None:
        return network
    return "none" if reach == "tools-only" else _ceiling()


__all__ = ["ceiling_refusal", "network_refusal", "opened_network"]
