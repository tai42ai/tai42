"""State templates installed with their jq files: a document and its file go in and out together.

The states facet's template writes (``app.states.put_template`` / ``put_templates`` / ``delete_template``, which
every door reaches: the HTTP door, the backup restore, a plugin) go through here, the one write path of a template
document. A write's jq files are one checked jq library write
(:func:`~tai42_skeleton.jq_library.checked_library_write`): its library lock is held outer, the states attachments
lock inner, the library the files make is pinned while the documents' programs compile, and the files are written
once every check of every document has passed, inside the transaction that writes the documents. The state store's
jq library referee, registered here, refuses a library write that breaks another stored template's programs.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from tai42_contract.app import tai42_app

from tai42_skeleton.jq_library import JqLibraryChanges, checked_library_write, template_file_id

if TYPE_CHECKING:
    from tai42_contract.states import StateMigration, StateTemplateDocument, StateTemplateSaved, WriteOrigin

    from tai42_skeleton.states.service import StatesService


def _no_files(_stored: frozenset[str]) -> JqLibraryChanges:
    return {}


async def install_templates(
    service: StatesService,
    entries: Sequence[tuple[StateTemplateDocument, str | None]],
    *,
    library_files: Callable[[frozenset[str]], JqLibraryChanges] = _no_files,
    replace: bool,
) -> list[StateTemplateDocument]:
    """Store every ``(document, jq)`` of ``entries`` through ``service``, each ``jq`` as its document's jq file.

    One checked jq library write: ``library_files`` (called with every stored library id, as the write calls its
    changes) adds the other library files written beside the templates, and the library every file makes is checked
    as one, every document compiling under it. ``jq`` ``None`` leaves a template with no jq file; a replace removes
    the one it had. With no entries the write is ``library_files`` alone and no template is read or written.

    An existing name without ``replace`` raises :class:`~tai42_contract.states.errors.TemplateExistsError`; a
    document that does not validate raises :class:`~tai42_contract.states.errors.TemplateValidationError`; the
    library the files make refusing, or a stored template it breaks, raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError`; a jq file to remove that a stored object holds raises
    :class:`~tai42_skeleton.template.errors.StoredObjectHeldError`; nothing is written then.
    """
    if not entries:
        async with checked_library_write(library_files) as write:
            await write.commit()
        return []
    # A name conflict answers before the library check; put_templates checks it again under its lock.
    for doc, _jq in entries:
        await service.refuse_existing_template(doc.name, replace=replace)

    async with checked_library_write(templates_library_changes(entries, library_files)) as write:
        return await service.put_templates([doc for doc, _jq in entries], replace=replace, before_write=write.commit)


def templates_library_changes(
    entries: Sequence[tuple[StateTemplateDocument, str | None]],
    library_files: Callable[[frozenset[str]], JqLibraryChanges] = _no_files,
) -> Callable[[frozenset[str]], JqLibraryChanges]:
    """The library changes of installing every ``(document, jq)`` of ``entries`` beside ``library_files``.

    Called with every stored library id, it answers the changes ``library_files`` makes of them with each ``jq`` as
    its document's jq file, ``None`` removing it.
    """

    def changes(stored: frozenset[str]) -> JqLibraryChanges:
        return {**library_files(stored), **{template_file_id(doc.name): jq for doc, jq in entries}}

    return changes


async def install_template(
    service: StatesService,
    doc: StateTemplateDocument,
    jq: str | None,
    *,
    replace: bool,
    migration: StateMigration | None = None,
    origin: WriteOrigin | None = None,
) -> StateTemplateSaved:
    """Store ``doc`` through ``service`` with ``jq`` as its jq file, as :func:`install_templates` stores a set.

    ``migration`` rewrites the records of every state the template is attached to
    (:meth:`~tai42_skeleton.states.service.StatesService.put_template`); its program compiles under the library the
    write makes.
    """
    await service.refuse_existing_template(doc.name, replace=replace)
    async with checked_library_write(templates_library_changes([(doc, jq)])) as write:
        return await service.put_template(
            doc, replace=replace, before_write=write.commit, migration=migration, origin=origin
        )


async def uninstall_template(service: StatesService, name: str) -> None:
    """Delete the template ``name`` and its jq file through ``service``.

    Refused while the template is attached, while another library file or a stored template calls a def its file
    defines, and while a stored object names its file; nothing is deleted then.
    """
    async with checked_library_write(lambda _stored: {template_file_id(name): None}) as write:
        await service.delete_template(name, before_delete=write.commit)


def register_states_jq_library_referee() -> None:
    """Register the state store's jq library referee into this epoch's referee registry."""
    from tai42_skeleton.app import instance

    tai42_app.storage.register_jq_library_referee(instance.app.states.jq_library_referee)


__all__ = [
    "install_template",
    "install_templates",
    "register_states_jq_library_referee",
    "templates_library_changes",
    "uninstall_template",
]
