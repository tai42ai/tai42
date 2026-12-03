"""The hold a deployment-wide configuration's write keeps on the stored files it names.

A configuration that governs every principal it reaches names a stored file only once the
file's maker has shared it with ``*``: its write naming one that is private, or shared with
named principals, is refused before anything is written. The write holds the files' records
from their check through its commit, so the check and the commit are one span: a write of a
record that would leave a file not shared with ``*`` waits for the configuration to land, and a
configuration whose file was lowered first reads the lowered record. A file's delete reads its
holders while it holds the record, so the configuration and the delete are ordered on it too: the
one landing second reads the other's commit. With access control off the one principal is
everyone a configuration governs: the records are held through the write and a file the records
lack is refused; the share state is not read. The hold writes no record: the file stays its maker's.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager

from tai42_contract.tools import TemplateRef

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_file_ownership
from tai42_skeleton.storage.references import canonical_stored_ids, record_fault_lines


@asynccontextmanager
async def hold_named_files(refs: Iterable[TemplateRef]) -> AsyncIterator[Mapping[str, StoredFileOwnership]]:
    """Hold the records of the stored files ``refs`` name through the block; yield them as they stood when locked.

    Held in every deployment, the share state left unread; an id the records lack is absent from
    the mapping. ``refs`` naming no canonical id holds and reads nothing.
    """
    resource_ids = canonical_stored_ids(refs)
    if not resource_ids:
        yield {}
        return
    async with stored_file_ownership().held(resource_ids) as held:
        yield held.records


def _unshared_lines(holder: str, refs: Iterable[TemplateRef], records: Mapping[str, StoredFileOwnership]) -> list[str]:
    """One line per distinct file ``holder`` names whose record is not shared with ``*``, in input order."""
    return [
        f"{holder} names file {resource_id}, which is not shared with everyone"
        for resource_id in dict.fromkeys(ref.id for ref in refs)
        if not records[resource_id].shared_with_everyone
    ]


@asynccontextmanager
async def hold_files_shared_with_everyone(
    holders: Iterable[tuple[str, Iterable[TemplateRef]]], error: Callable[[str], Exception]
) -> AsyncIterator[None]:
    """Hold the stored files one write's configurations name through the block; raise ``error`` where one is refused.

    Each holder is one configuration the write makes and the references it names; its name is
    its kind and name, as the refusal prints it (``role <name>``, ``principal <id>``,
    ``setting <name>``). A reference naming no stored file by the held records is refused with
    the existence check's lines; otherwise, with access control on, each holder's distinct file
    not shared with ``*`` is one line, in input order, joined by newlines. The write lands inside
    the block.
    """
    named = [(holder, list(refs)) for holder, refs in holders]
    refs = [ref for _holder, holder_refs in named for ref in holder_refs]
    async with hold_named_files(refs) as records:
        lines = list(record_fault_lines(refs, records).values())
        if not lines and access_control_settings().enable:
            lines = [line for holder, holder_refs in named for line in _unshared_lines(holder, holder_refs, records)]
        if lines:
            raise error("\n".join(lines))
        yield


@asynccontextmanager
async def hold_files_shared_with_everyone_per_configuration[K](
    configurations: Mapping[K, tuple[str, Sequence[TemplateRef]]],
) -> AsyncIterator[dict[K, str]]:
    """Hold the stored files several configurations name through the block, in one hold; answer each one's refusal.

    ``configurations`` maps a key to a configuration's name, as the refusal prints it, and the
    references it names. The block receives, by key, the refusal of each configuration refused:
    its references' existence-check lines, by the held records, where one names no stored file,
    else, with access control on, one line per distinct file it names not shared with ``*``,
    joined by newlines. The writes of the others land inside the block.
    """
    refs = [ref for _holder, holder_refs in configurations.values() for ref in holder_refs]
    async with hold_named_files(refs) as records:
        faults = record_fault_lines(refs, records)
        share_read = access_control_settings().enable
        refusals: dict[K, str] = {}
        for key, (holder, holder_refs) in configurations.items():
            lines = [faults[ref] for ref in dict.fromkeys(holder_refs) if ref in faults]
            if not lines and share_read:
                lines = _unshared_lines(holder, holder_refs, records)
            if lines:
                refusals[key] = "\n".join(lines)
        yield refusals


__all__ = ["hold_files_shared_with_everyone", "hold_files_shared_with_everyone_per_configuration", "hold_named_files"]
