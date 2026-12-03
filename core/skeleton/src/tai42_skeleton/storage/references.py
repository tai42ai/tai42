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
from collections.abc import Callable, Coroutine, Iterable, Mapping
from typing import Any

from tai42_contract.ownership import RecordDisabledError
from tai42_contract.tools import TemplateRef

from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_file_ownership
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


def _path_fault(resource_id: str) -> str | None:
    """The path guard's fault line text for a non-canonical ``resource_id``, else ``None``."""
    try:
        safe_template_path(resource_id)
    except UnsafeTemplatePathError as exc:
        return f": {exc}"
    return None


def canonical_stored_ids(refs: Iterable[TemplateRef]) -> list[str]:
    """The distinct ids ``refs`` name that the path guard admits, in input order: the ids a store is asked about."""
    return [resource_id for resource_id in dict.fromkeys(ref.id for ref in refs) if _path_fault(resource_id) is None]


def _lines(refs: Iterable[TemplateRef], faults: Mapping[str, str | None]) -> dict[TemplateRef, str]:
    """The fault line of each distinct reference whose id ``faults`` faults, keyed by reference, in input order."""
    return {
        ref: f"stored id {ref.id!r} at {ref.site}{fault}"
        for ref in dict.fromkeys(refs)
        if (fault := faults[ref.id]) is not None
    }


async def _fault_lines(
    refs: Iterable[TemplateRef], fault: Callable[[str], Coroutine[Any, Any, str | None]]
) -> dict[TemplateRef, str]:
    """The fault line of each reference ``fault`` refuses, keyed by reference, in input order.

    De-duplicated by (id, site); a non-canonical id answers the path guard's line unasked; each
    distinct canonical id is asked once, every ask in flight at once in one task group. A store
    failure cancels the asks still in flight and propagates: a lone failure as itself, failures
    that landed together as their ``ExceptionGroup``.
    """
    refs = list(refs)
    asked = canonical_stored_ids(refs)
    try:
        async with asyncio.TaskGroup() as group:
            checks = [group.create_task(fault(resource_id)) for resource_id in asked]
    except ExceptionGroup as failed:
        if len(failed.exceptions) == 1:
            raise failed.exceptions[0] from None
        raise
    faults: dict[str, str | None] = {ref.id: _path_fault(ref.id) for ref in refs}
    faults.update({resource_id: check.result() for resource_id, check in zip(asked, checks, strict=True)})
    return _lines(refs, faults)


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


def record_fault_lines(
    refs: Iterable[TemplateRef], records: Mapping[str, StoredFileOwnership]
) -> dict[TemplateRef, str]:
    """The fault line of each reference naming no stored file by ``records``, keyed by reference, in input order.

    ``records`` holds the records of the ids :func:`canonical_stored_ids` gives, as read; an id
    with no record there is no stored file. A non-canonical id answers the path guard's line.
    """
    refs = list(refs)
    faults = {ref.id: _path_fault(ref.id) or (None if ref.id in records else _NOT_STORED) for ref in refs}
    return _lines(refs, faults)


async def template_record_fault_lines(refs: Iterable[TemplateRef]) -> dict[TemplateRef, str]:
    """The fault line of each reference naming no stored file by the records, read now, keyed by reference."""
    refs = list(refs)
    resource_ids = canonical_stored_ids(refs)
    records = await stored_file_ownership().get_many(resource_ids) if resource_ids else {}
    return record_fault_lines(refs, records)


async def assert_templates_recorded(refs: Iterable[TemplateRef], error: Callable[[str], Exception]) -> None:
    """Raise ``error`` with every fault line, newline-joined, when a reference names no stored file by the records."""
    lines = list((await template_record_fault_lines(refs)).values())
    if lines:
        raise error("\n".join(lines))


__all__ = [
    "assert_templates_recorded",
    "assert_templates_usable",
    "canonical_stored_ids",
    "record_fault_lines",
    "template_fault_lines",
    "template_record_fault_lines",
    "template_reference_faults",
]
