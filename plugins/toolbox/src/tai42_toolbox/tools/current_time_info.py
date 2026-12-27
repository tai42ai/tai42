"""The ``current_time_info`` tool: current time as a structured object.

No heavy backing dependency, so this module imports cleanly in the base install.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from tai42_contract.app import tai42_app

from tai42_toolbox._internal.tools.moment_parts import moment_parts, zoned_parts


@tai42_app.tools.tool(tags={"time"})
async def current_time_info() -> dict[str, Any]:
    """Return the current time as a structured object.

    Contains UTC details, local-system-time details (timezone name, offset,
    broken-down parts), and high-precision system timestamps.
    """
    now_utc = datetime.now(UTC)
    now_local = now_utc.astimezone()

    return {
        "utc": moment_parts(now_utc),
        "local": zoned_parts(now_local),
        "system": {
            "epoch_seconds": time.time(),
            "epoch_nanoseconds": time.time_ns(),
        },
    }
