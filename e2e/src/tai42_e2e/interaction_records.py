"""What the interactions store holds of an ask and the API never serializes: its callback ticket and its address."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

import redis as redis_lib

from tai42_e2e.stack import TaiStack


@contextmanager
def _store(stack: TaiStack) -> Iterator[redis_lib.Redis]:
    host, port = stack.infra.settings.redis_host_port
    client = redis_lib.Redis(host=host, port=port, db=stack.resources.redis_idx, decode_responses=True)
    try:
        yield client
    finally:
        client.close()


def _prefix(stack: TaiStack) -> str:
    return f"{stack.resources.bus_namespace}:interactions:"


def callback_ticket(stack: TaiStack, interaction_id: str) -> str:
    """The callback ticket of ``interaction_id``: the ``ticket:<ticket>`` key whose value names the interaction."""
    with _store(stack) as client:
        for key in client.scan_iter(match=f"{_prefix(stack)}ticket:*"):
            if client.get(key) == interaction_id:
                return key.rsplit(":", 1)[-1]
    raise AssertionError(f"no callback ticket in Redis for interaction {interaction_id}")


def stored_address(stack: TaiStack, interaction_id: str) -> dict[str, str | None]:
    """The ``audience``, ``audience_kind`` and ``key`` the ask's record keeps; an absent field ``None``."""
    fields = ("audience", "audience_kind", "key")
    with _store(stack) as client:
        values = cast("list[str | None]", client.hmget(f"{_prefix(stack)}state:{interaction_id}", list(fields)))
    return dict(zip(fields, values, strict=True))


__all__ = ["callback_ticket", "stored_address"]
