"""A sandbox's network tier: the tier an asked network and a person's network reach give, and its refusals.

Both are read against the deployment ceiling as it is now.
"""

from __future__ import annotations

from tai42_contract.sandbox import SandboxRefusedError
from tai42_contract.sandbox.models import SandboxNetwork
from tai42_contract.sandbox.policy import network_openness

from tai42_skeleton.access_control.management import principal_display_name
from tai42_skeleton.app import instance
from tai42_skeleton.operations.limits.effective import effective_limits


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


async def network_for_person(asked: SandboxNetwork | None, person: str, *, asker: str) -> SandboxNetwork:
    """The tier a sandbox of ``person`` runs on: ``asked``, else the most the person's network reach allows.

    An ``asked`` above the reach or the deployment ceiling raises :class:`SandboxRefusedError`, ``asker`` naming
    what asks for it as :func:`network_refusal` takes it.
    """
    reach = (await effective_limits(person)).values.network_reach
    if asked is None:
        return opened_network(None, reach)
    refusal = network_refusal(asked, reach, asker=asker, person=f"{await principal_display_name(person)}'s")
    if refusal is not None:
        raise SandboxRefusedError(refusal)
    return asked


__all__ = ["ceiling_refusal", "network_for_person", "network_refusal", "opened_network"]
