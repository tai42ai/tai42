"""The local provider's support for the kit's conformance suite: its reader of a session's host objects.

:func:`session_objects_reader` gives the suite's ``describe``: the host's account of a session's
objects as an operator of the host reads them without entering the session.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from tai42_kit.sandbox.host_compute_record import RECORD_NAME
from tai42_kit.sandbox.ledger import SessionRow

from tai42_sandbox_local.computes import SESSIONS_DIRECTORY


def session_objects_reader(root: Path) -> Callable[[SessionRow], Awaitable[str]]:
    """The host's account of a session's objects under ``root``: its key's computes, their records and its disks.

    A session's processes are host processes, whose records the suite's process-list reader already covers.
    """

    async def describe(row: SessionRow) -> str:
        key = row.workspace_key
        computes = sorted(path for path in (root / SESSIONS_DIRECTORY).glob(f"{key}.*") if path.is_dir())
        disks = sorted(path for path in root.glob(f"tai-sbx.{key}.*") if path.is_dir())
        if not computes:
            raise AssertionError(f"the host shows no compute for workspace {key}")
        listing = [str(path) for place in [*computes, *disks] for path in [place, *sorted(place.rglob("*"))]]
        records = [compute / RECORD_NAME for compute in computes]
        return "\n".join([*listing, *(path.read_text(encoding="utf-8") for path in records if path.is_file())])

    return describe
