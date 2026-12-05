"""The outbound sends a recording channel stub holds, waited for by the text they carry."""

from __future__ import annotations

from typing import Any, Protocol

from tai42_e2e.waiting import wait_for_async


class RecordsSends(Protocol):
    """Anything that answers the outbound sends it recorded carrying a text."""

    def sends_matching(self, text: str) -> list[dict[str, Any]]: ...


async def wait_one_send(fake: RecordsSends, needle: str, *, deadline: float = 12.0) -> dict[str, Any]:
    """Wait until ``fake`` recorded an outbound send carrying ``needle``, assert it recorded exactly one, and
    return it."""
    label = type(fake).__name__

    async def probe() -> list[dict[str, Any]]:
        return fake.sends_matching(needle)

    records = await wait_for_async(
        probe, deadline=deadline, message=f"{label}: no send carrying {needle!r} was recorded"
    )
    assert len(records) == 1, f"{label}: expected exactly one send carrying {needle!r}, saw {len(records)}"
    return records[0]


__all__ = ["RecordsSends", "wait_one_send"]
