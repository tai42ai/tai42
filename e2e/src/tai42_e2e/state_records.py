"""Shared legs for a spec that reads back what a turn, a run or a fire wrote to the platform state store.

The state is declared, and its subjects and records read, through the platform's own
``/api/states`` doors, so a spec asserts on what the store persisted, not on what the target returned.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.waiting import wait_for_async


async def declare_state(api: ApiClient, name: str, default_kind: str, properties: dict[str, Any]) -> None:
    """Declare (create-or-replace) the state ``name`` whose one subject kind is ``default_kind``."""
    await api.put(
        f"/api/states/{name}",
        json={
            "declaration": {
                "description": "e2e status",
                "schema": {"type": "object", "properties": properties},
                "subject_kinds": [default_kind],
                "default_subject_kind": default_kind,
            }
        },
    )


async def wait_subjects(api: ApiClient, state: str, count: int) -> list[dict[str, Any]]:
    """The state's subjects once at least ``count`` of them exist."""

    async def probe() -> list[dict[str, Any]] | None:
        page = await api.get(f"/api/states/{state}/subjects")
        subjects = page["subjects"]
        return subjects if len(subjects) >= count else None

    return await wait_for_async(probe, deadline=30.0, message=f"state {state!r} never reached {count} subject(s)")


def record_path(state: str, subject: dict[str, Any]) -> str:
    """The records door path of ``subject``'s record in ``state``.

    Each segment is percent-encoded with ``/`` too, so a key carrying ``/`` (a thread id) stays one segment."""
    parts = (state, subject["target_kind"], subject["target_name"], subject["kind"], subject["key"])
    return "/api/states/{}/records/{}/{}/{}/{}".format(*(quote(part, safe="") for part in parts))


async def thread_record_path(api: ApiClient, state: str) -> str:
    """The records door path of ``state``'s one record once it exists, keyed on the turn's thread.

    A binding that names no subject keys its record so."""
    (subject,) = await wait_subjects(api, state, 1)
    assert subject["subject"]["kind"] == "thread", subject
    return record_path(state, subject["subject"])


async def wait_record(api: ApiClient, path: str, accept: Any, message: str) -> dict[str, Any]:
    """The record at ``path`` once ``accept(record)`` holds."""

    async def probe() -> dict[str, Any] | None:
        record = await api.get(path)
        return record if accept(record) else None

    return await wait_for_async(probe, deadline=30.0, message=message)


async def record_writes(api: ApiClient, path: str) -> list[dict[str, Any]]:
    """The write-ledger rows of the record at ``path``."""
    return (await api.get(f"{path}/writes"))["items"]
