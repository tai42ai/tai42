"""An interaction's callback ticket, read from the stack's Redis where the interactions store keeps it."""

from __future__ import annotations

import redis as redis_lib

from tai42_e2e.stack import TaiStack


def callback_ticket(stack: TaiStack, interaction_id: str) -> str:
    """The callback ticket for ``interaction_id``: the store maps ``interactions:ticket:<ticket>`` to the interaction
    id, and the admin API never serializes the ticket, a bearer capability."""
    host, port = stack.infra.settings.redis_host_port
    client = redis_lib.Redis(host=host, port=port, db=stack.resources.redis_idx, decode_responses=True)
    try:
        for key in client.scan_iter(match=f"{stack.resources.bus_namespace}:interactions:ticket:*"):
            if client.get(key) == interaction_id:
                return key.rsplit(":", 1)[-1]
    finally:
        client.close()
    raise AssertionError(f"no callback ticket in Redis for interaction {interaction_id}")


__all__ = ["callback_ticket"]
