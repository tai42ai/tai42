"""The records a case's script writes down on the engine's home, one JSON object a line, as the case reads them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tai42_e2e.waiting import wait_for_async


async def written_down(home: Path, record: str, count: int, *, deadline: float) -> list[dict[str, Any]]:
    """The lines of ``record`` on ``home``, in order, once ``count`` whole ones are written; never more."""

    async def written() -> list[str] | None:
        path = home / record
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        lines = text.splitlines() if text.endswith("\n") else []
        return lines if len(lines) >= count else None

    lines = await wait_for_async(
        written, deadline=deadline, interval=0.02, message=f"{home} never had {count} {record}"
    )
    assert len(lines) == count, lines
    return [json.loads(line) for line in lines]
