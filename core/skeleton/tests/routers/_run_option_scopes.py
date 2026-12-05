"""The memory a run's options address."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_contract.agent import AddressedMemory


def option_scopes_memory(run_kwargs: Mapping[str, Any]) -> AddressedMemory:
    """The thread and checkpoint ids the ``scope`` of a run's engine and role options carries."""
    threads: set[str] = set()
    checkpoints: set[str] = set()
    for field in ("engine_options", "role_options"):
        scope = (run_kwargs.get(field) or {}).get("scope") or {}
        if "thread" in scope:
            threads.add(scope["thread"])
        if "checkpoint" in scope:
            checkpoints.add(scope["checkpoint"])
    return AddressedMemory(thread_ids=frozenset(threads), checkpoint_ids=frozenset(checkpoints))
