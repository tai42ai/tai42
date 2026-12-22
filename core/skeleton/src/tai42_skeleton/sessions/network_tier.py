"""A session's network tier: the tier an open computes from its template and its opener's reach, and its refusals.

The open's route and the fork's holder read a tier's refusals here against the deployment ceiling and
the opener's reach as they are now; a template's validation reads the ceiling's alone.
"""

from __future__ import annotations

from tai42_contract.sandbox.models import SandboxNetwork
from tai42_contract.sandbox.policy import network_openness
from tai42_contract.sessions import AgentTemplate

from tai42_skeleton.app import instance


def _ceiling() -> SandboxNetwork:
    return instance.app.sandboxes.sandbox_policy().egress


def ceiling_refusal(network: SandboxNetwork) -> str | None:
    """Why ``network`` is refused above the deployment ceiling, or ``None`` where the ceiling allows it."""
    ceiling = _ceiling()
    if network_openness(network) > network_openness(ceiling):
        return f"network {network} is above the deployment ceiling {ceiling}"
    return None


def network_refusal(agent: str, network: SandboxNetwork, reach: str) -> str | None:
    """Why a session of ``agent`` on ``network`` is refused to an opener of ``reach``, or ``None`` where it opens."""
    refusal = ceiling_refusal(network)
    if refusal is None and reach == "tools-only" and network != "none":
        return f"your network reach is platform tools only; agent {agent} asks for network {network}"
    return refusal


def opened_network(template: AgentTemplate, reach: str) -> SandboxNetwork:
    """The tier an open of ``template`` computes under ``reach``: the template's, else the reach's own tier."""
    if template.network is not None:
        return template.network
    return "none" if reach == "tools-only" else _ceiling()


__all__ = ["ceiling_refusal", "network_refusal", "opened_network"]
