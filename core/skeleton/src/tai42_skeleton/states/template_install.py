"""State templates installed with their jq files: a document and its file go in and out together.

The states facet's template writes (``app.states.put_template`` / ``delete_template``, which every door reaches: the
HTTP door, a plugin) go through here, the one write path of a template document; a backup restore writes a
template's document in the ``states`` section and its jq file in the ``jq_library`` section, each proven in its own
section. A write's jq files are one checked jq library write
(:func:`~tai42_skeleton.jq_library.checked_library_write`): its library lock is held outer, the states attachments
lock inner, each file is rendered once as the writer, the library the files make is pinned while the documents'
programs compile, and the files are written once every check of every document has passed, inside the transaction that
writes the documents.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from tai42_skeleton.jq_library import JqLibraryChanges, checked_library_write, rendered_library_files, template_file_id

if TYPE_CHECKING:
    from tai42_contract.states import StateMigration, StateTemplateDocument, StateTemplateSaved, WriteOrigin

    from tai42_skeleton.states.service import StatesService


async def install_templates(
    service: StatesService,
    entries: Sequence[tuple[StateTemplateDocument, str | None]],
    *,
    replace: bool,
) -> list[StateTemplateDocument]:
    """Store every ``(document, jq)`` of ``entries`` through ``service``, each ``jq`` as its document's jq file.

    One checked jq library write: every file's defs, and every document, compile under the library the files make.
    ``jq`` ``None`` leaves a template with no jq file; a replace removes the one it had. With no entries nothing is
    read or written.

    An existing name without ``replace`` raises :class:`~tai42_contract.states.errors.TemplateExistsError`; a
    document that does not validate raises :class:`~tai42_contract.states.errors.TemplateValidationError`; the
    library the files make refusing raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError`; a jq file to remove that a stored object holds raises
    :class:`~tai42_skeleton.template.errors.StoredObjectHeldError`; nothing is written then.
    """
    if not entries:
        return []
    # A name conflict answers before the library check; put_templates checks it again under its lock.
    for doc, _jq in entries:
        await service.refuse_existing_template(doc.name, replace=replace)

    async with checked_library_write(await _templates_library_changes(entries)) as write:
        return await service.put_templates([doc for doc, _jq in entries], replace=replace, before_write=write.commit)


async def _templates_library_changes(
    entries: Sequence[tuple[StateTemplateDocument, str | None]],
) -> Callable[[frozenset[str]], JqLibraryChanges]:
    """The library changes of installing every ``(document, jq)`` of ``entries``: each ``jq`` as its document's jq file.

    Each ``jq`` is rendered as the acting principal; ``None`` removes the file.
    """
    texts = await rendered_library_files({template_file_id(doc.name): jq for doc, jq in entries if jq is not None})

    def changes(_stored: frozenset[str]) -> JqLibraryChanges:
        return {template_file_id(doc.name): texts.get(template_file_id(doc.name)) for doc, _jq in entries}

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
    async with checked_library_write(await _templates_library_changes([(doc, jq)])) as write:
        return await service.put_template(
            doc, replace=replace, before_write=write.commit, migration=migration, origin=origin
        )


async def uninstall_template(service: StatesService, name: str) -> None:
    """Delete the template ``name`` and its jq file through ``service``.

    Refused while the template is attached and while a stored object names its file; nothing is deleted then.
    """
    async with checked_library_write(lambda _stored: {template_file_id(name): None}) as write:
        await service.delete_template(name, before_delete=write.commit)


__all__ = [
    "install_template",
    "install_templates",
    "uninstall_template",
]
