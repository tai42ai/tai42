"""The stored jq library as a holder of the stored texts its files read: its verdict on a write, its answer to a delete.

A library file reads every text it includes, extends or imports, as another template does. A write of such a text is
judged as the library's own write is judged: by the acting principal, every file rendered with the new text in place,
then built and proved. What meets a text out of the acting principal's reach is not judged by the write but where it
renders, as its user. A delete of a text a file reaches by a literal name, at any depth, is refused. The files under
:data:`~tai42_skeleton.jq_library.LIBRARY_DIR_ID` are written only by the checked library write, which judges the
whole library it makes before it commits file by file, so the library answers nothing for an id under it. Each holder:
locator ``{"template": <id>}``, carrying the kind's feature tag (:mod:`~tai42_skeleton.tools.holder_kinds`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import JqLibrary

from tai42_skeleton.jq_library import (
    LIBRARY_DIR_ID,
    any_file_reads,
    in_library_place,
    library_candidate,
    library_texts,
)
from tai42_skeleton.template.errors import NOT_UTF8_CONTENT
from tai42_skeleton.tools import holder_kinds


@dataclass(frozen=True)
class LibraryVerdict:
    """The library's answer to a write of a stored text: its refusal, if any, and the library the write leaves.

    ``library`` is ``None`` where the write leaves the live library.
    """

    refusal: ReferenceHolder | None
    library: JqLibrary | None


async def library_write_verdict(template_id: str, text: str | None, standing_in: Mapping[str, str]) -> LibraryVerdict:
    """The library's verdict on ``text`` as the new text stored at ``template_id``.

    ``text`` is ``None`` when the new content is not UTF-8 text; each text of ``standing_in`` takes the place of the
    stored text at its id, ``text`` among them. The files are those the write leaves: the restore's changes where a
    ``jq_library`` restore is in progress, else the held texts. Where none reads ``template_id`` the library left is
    the restore's, else the live one. Content that is not UTF-8 text is the refusal of a library that reads it; any
    other content builds the library as the acting principal renders it, and a
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` refusing it is the refusal, unless it met a text out of the
    acting principal's reach. The error refusing the held texts' read, and any other fault, raise.
    """
    from tai42_skeleton.app import instance
    from tai42_skeleton.backup.jq_library_section import restored_library
    from tai42_skeleton.states.service.program_compile import judged_at_use

    restored = await restored_library()
    left = LibraryVerdict(None, None if restored is None else restored.library)
    manager = instance.app.storage.resource_manager
    if in_library_place(template_id) or not manager.has_provider:
        return left
    changes = {} if restored is None else restored.changes
    files = await instance.app._jq_library.texts() if restored is None else await library_texts(manager, changes)
    if not await any_file_reads(manager, files, template_id, standing_in):
        return left
    if text is None:
        return LibraryVerdict(_write_holder(template_id, NOT_UTF8_CONTENT), left.library)
    try:
        library = await library_candidate(manager, changes, instance.app.bus, standing_in=standing_in)
    except JqLibraryError as exc:
        return left if judged_at_use(exc) else LibraryVerdict(_write_holder(template_id, str(exc)), left.library)
    return LibraryVerdict(None, library)


async def library_holders_of(ids: frozenset[str]) -> list[ReferenceHolder]:
    """A holder for each of ``ids`` a held library file reaches by a literal name, at any depth, in id order.

    Nothing for an id under the library's directory, or with no storage provider. The error refusing the held texts'
    read, and a store fault, raise.
    """
    from tai42_skeleton.app import instance

    targets = sorted(template_id for template_id in ids if not in_library_place(template_id))
    manager = instance.app.storage.resource_manager
    if not targets or not manager.has_provider:
        return []
    files = frozenset(await instance.app._jq_library.texts())
    kind = holder_kinds.JQ_LIBRARY
    return [
        kind.holder(
            name=LIBRARY_DIR_ID,
            locator={"template": template_id},
            summary=f"{kind.kind} {LIBRARY_DIR_ID!r} reads {template_id!r}",
        )
        for template_id in targets
        if await manager.roots_reaching(files, frozenset({template_id}))
    ]


def _write_holder(template_id: str, reason: str) -> ReferenceHolder:
    kind = holder_kinds.JQ_LIBRARY
    return kind.holder(
        name=LIBRARY_DIR_ID,
        locator={"template": template_id},
        summary=f"{kind.kind} {LIBRARY_DIR_ID!r} reads {template_id!r}; the new text fails there: {reason}",
    )


__all__ = ["LibraryVerdict", "library_holders_of", "library_write_verdict"]
