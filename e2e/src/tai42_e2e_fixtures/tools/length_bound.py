"""The bound on how long a probe call may last, so that a mis-scripted test cannot hold a process for long."""

from __future__ import annotations


def require_length_within(tool: str, seconds: float, bound: float) -> None:
    """Refuse a call of ``tool`` asked to last over ``bound`` seconds."""
    if seconds > bound:
        raise ValueError(f"{tool} bound exceeded: {seconds} > {bound} seconds")


__all__ = ["require_length_within"]
