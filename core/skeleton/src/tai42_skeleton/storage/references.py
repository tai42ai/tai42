"""The check that a stored id a write names is a stored file, from the stored files' records.

A write of a personal thing names a stored id as its writer's use of that file: each id is asked
the one use check as the acting principal, so an id out of the writer's reach and an absent one
get one answer, ``is not a stored template``, and a disabled file the kind's refusal. A write of a
deployment-wide configuration, and a restore's write for a record's owner, name a file no
principal uses as their own: they ask the records whether each id is a stored file. The bare id
is checked for every slot: a template a slot names by id has its default stored,
whatever locale variants sit beside it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from typing import Any

from tai42_contract.ownership import RecordDisabledError
from tai42_contract.tools import TemplateRef

from tai42_skeleton.storage.ownership import stored_file_ownership
from tai42_skeleton.storage.stored_files import check_stored_file_use
from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path

_NOT_STORED = " is not a stored template"


async def _use_fault(resource_id: str) -> str | None:
    """Why the writer may not name ``resource_id`` (the text after ``stored id '<id>' at <site>``), else ``None``."""
    try:
        await check_stored_file_use(resource_id)
    except FileNotFoundError:
        return _NOT_STORED
    except RecordDisabledError as exc:
        return f": {exc}"
    return None


async def _record_fault(resource_id: str) -> str | None:
    """Why ``resource_id`` is no stored file by its record, else ``None``."""
    if await stored_file_ownership().get(resource_id) is None:
        return _NOT_STORED
    return None


async def _fault_lines(
    refs: Iterable[TemplateRef], fault: Callable[[str], Coroutine[Any, Any, str | None]]
) -> dict[TemplateRef, str]:
    """The fault line of each reference ``fault`` refuses, keyed by reference, in input order.

    De-duplicated by (id, site); a non-canonical id answers the path guard's line unasked; each
    distinct canonical id is asked once, every ask in flight at once in one task group. A store
    failure cancels the asks still in flight and propagates: a lone failure as itself, failures
    that landed together as their ``ExceptionGroup``.
    """
    unique = list(dict.fromkeys(refs))
    faults: dict[str, str | None] = {}
    asked: list[str] = []
    for resource_id in dict.fromkeys(ref.id for ref in unique):
        try:
            safe_template_path(resource_id)
        except UnsafeTemplatePathError as exc:
            faults[resource_id] = f": {exc}"
            continue
        asked.append(resource_id)
    try:
        async with asyncio.TaskGroup() as group:
            checks = [group.create_task(fault(resource_id)) for resource_id in asked]
    except ExceptionGroup as failed:
        if len(failed.exceptions) == 1:
            raise failed.exceptions[0] from None
        raise
    faults.update({resource_id: check.result() for resource_id, check in zip(asked, checks, strict=True)})
    return {ref: f"stored id {ref.id!r} at {ref.site}{faults[ref.id]}" for ref in unique if faults[ref.id] is not None}


async def template_fault_lines(refs: Iterable[TemplateRef]) -> dict[TemplateRef, str]:
    """The fault line of each reference the writer may not name, keyed by reference, in input order."""
    return await _fault_lines(refs, _use_fault)


async def template_reference_faults(refs: Iterable[TemplateRef]) -> list[str]:
    """One line per reference the writer may not name, in input order, de-duplicated by (id, site)."""
    return list((await template_fault_lines(refs)).values())


async def assert_templates_usable(refs: Iterable[TemplateRef], error: Callable[[str], Exception]) -> None:
    """Raise ``error`` with every fault line, joined by newlines, when the writer may not name a reference."""
    lines = await template_reference_faults(refs)
    if lines:
        raise error("\n".join(lines))


async def template_record_fault_lines(refs: Iterable[TemplateRef]) -> dict[TemplateRef, str]:
    """The fault line of each reference naming no stored file by the records, keyed by reference, in input order."""
    return await _fault_lines(refs, _record_fault)


async def assert_templates_recorded(refs: Iterable[TemplateRef], error: Callable[[str], Exception]) -> None:
    """Raise ``error`` with every fault line, newline-joined, when a reference names no stored file by the records."""
    lines = list((await template_record_fault_lines(refs)).values())
    if lines:
        raise error("\n".join(lines))


__all__ = [
    "assert_templates_recorded",
    "assert_templates_usable",
    "template_fault_lines",
    "template_record_fault_lines",
    "template_reference_faults",
]
