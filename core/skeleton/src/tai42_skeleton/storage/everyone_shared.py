"""The check that a deployment-wide configuration names only stored files shared with everyone.

A configuration that governs every principal it reaches names a stored file only once the
file's maker has shared it with ``*``: its write naming one that is private, or shared with
named principals, is refused before anything is written. With access control off the one
principal is everyone a configuration governs, and the share state is not read. The check reads
the files' records and acts on none of them: the file stays its maker's, held as it is while a
configuration names it shared with ``*``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from tai42_contract.tools import TemplateRef

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.storage.ownership import stored_file_ownership
from tai42_skeleton.storage.references import assert_templates_recorded


async def assert_shared_with_everyone(
    holder: str, refs: Iterable[TemplateRef], error: Callable[[str], Exception]
) -> None:
    """Raise ``error`` when a reference of the one configuration ``holder`` is refused.

    The check of :func:`assert_all_shared_with_everyone` for one holder.
    """
    await assert_all_shared_with_everyone([(holder, refs)], error)


async def assert_all_shared_with_everyone(
    holders: Iterable[tuple[str, Iterable[TemplateRef]]], error: Callable[[str], Exception]
) -> None:
    """Raise ``error`` when a reference names no stored file, or a stored file not shared with everyone.

    Each holder is one configuration a write makes and the references it names; its name is its
    kind and name, as the refusal prints it (``role <name>``, ``principal <id>``,
    ``setting <name>``). A reference naming no stored file is refused with the existence check's
    lines; otherwise each holder's distinct file not shared with ``*`` is one line, in input
    order, joined by newlines. The records are read once, and not at all for no reference; with
    access control off only the existence check reads them.
    """
    named = [(holder, list(refs)) for holder, refs in holders]
    refs = [ref for _holder, holder_refs in named for ref in holder_refs]
    await assert_templates_recorded(refs, error)
    resource_ids = list(dict.fromkeys(ref.id for ref in refs))
    if not resource_ids or not access_control_settings().enable:
        return
    records = await stored_file_ownership().get_many(resource_ids)
    unshared = {
        resource_id
        for resource_id in resource_ids
        if (record := records.get(resource_id)) is None or not record.shared_with_everyone
    }
    lines = [
        f"{holder} names file {resource_id}, which is not shared with everyone"
        for holder, holder_refs in named
        for resource_id in dict.fromkeys(ref.id for ref in holder_refs)
        if resource_id in unshared
    ]
    if lines:
        raise error("\n".join(lines))


__all__ = ["assert_all_shared_with_everyone", "assert_shared_with_everyone"]
