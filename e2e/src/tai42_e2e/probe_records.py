"""The values the ``e2e_record`` probe pushes under a key on a stack, read decoded or waited for."""

from __future__ import annotations

import json
from typing import Any

from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async


async def first_record(
    stack: TaiStack, key: str, *, deadline: float, message: str, interval: float = 0.1
) -> dict[str, Any]:
    """The first value recorded under ``key``, decoded, once one is there."""

    async def recorded() -> dict[str, Any] | None:
        records = decoded_records(stack, key)
        return records[0] if records else None

    return await wait_for_async(recorded, deadline=deadline, interval=interval, message=message)


def decoded_records(stack: TaiStack, key: str) -> list[dict[str, Any]]:
    """Every value recorded under ``key`` so far, decoded, oldest first."""
    return [json.loads(raw) for raw in stack.records(key)]


async def single_record(stack: TaiStack, key: str, *, more_than_one: str) -> dict[str, Any] | None:
    """The one value recorded under ``key``, decoded, or ``None`` until it lands.

    A second record fails the read with ``more_than_one`` and the records.
    """
    records = decoded_records(stack, key)
    if not records:
        return None
    assert len(records) == 1, f"{more_than_one}: {records}"
    return records[0]


def record_values(stack: TaiStack, key: str) -> list[str]:
    """The ``value`` field of every record under ``key`` so far, oldest first."""
    return [record["value"] for record in decoded_records(stack, key)]


async def wait_decoded_records(
    stack: TaiStack, key: str, *, count: int = 1, deadline: float = 30.0, message: str | None = None
) -> list[dict[str, Any]]:
    """Every value recorded under ``key``, decoded, oldest first, once at least ``count`` are there.

    A timeout fails with ``message``, by default the count the records fell short of.
    """

    async def recorded() -> list[dict[str, Any]] | None:
        records = decoded_records(stack, key)
        return records if len(records) >= count else None

    return await wait_for_async(
        recorded, deadline=deadline, message=message or f"fewer than {count} records under {key!r}"
    )


__all__ = ["decoded_records", "first_record", "record_values", "single_record", "wait_decoded_records"]
