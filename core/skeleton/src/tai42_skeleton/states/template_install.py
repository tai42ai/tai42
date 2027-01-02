"""A state template installed with its jq file: a document and its file go in and out together.

The states facet's template writes (``app.states.put_template`` / ``delete_template``, which every door reaches: the
HTTP door, a plugin) go through here, the one write path of a template document; a backup restore writes a
template's document in the ``states`` section and its jq file in the ``jq_library`` section, each proven in its own
section. A write's jq file is a checked jq library write
(:func:`~tai42_skeleton.jq_library.writes.checked_library_write`): its library lock is held outer, the states
attachments lock inner, the file is rendered once as the writer, the writer's view of the library the file makes is
pinned while the document's programs compile, and the file is written once every check of the document has passed,
inside the transaction that writes the document.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.jq_library.places import template_file_id
from tai42_skeleton.jq_library.writes import LibraryWrite, checked_library_write, rendered_library_files
from tai42_skeleton.ownership.standing import acting_owner

if TYPE_CHECKING:
    from tai42_contract.states import StateMigration, StateTemplateDocument, StateTemplateSaved, WriteOrigin

    from tai42_skeleton.states.service.service import StatesService


async def install_template(
    service: StatesService,
    doc: StateTemplateDocument,
    jq: str | None,
    *,
    replace: bool,
    migration: StateMigration | None = None,
    origin: WriteOrigin | None = None,
) -> StateTemplateSaved:
    """Store ``doc`` through ``service`` with ``jq``, as typed, as its jq file.

    The file's defs, and the document, compile under the library the file makes. ``jq`` ``None`` leaves the template
    with no jq file; a replace removes the one it had. ``migration`` rewrites the records of every state the template
    is attached to (:meth:`~tai42_skeleton.states.service.service.StatesService.put_template`); its program compiles
    under the library the write makes.

    An existing name without ``replace`` raises :class:`~tai42_contract.states.errors.TemplateExistsError`; a
    document that does not validate raises :class:`~tai42_contract.states.errors.TemplateValidationError`; the
    library the file makes refusing raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError`; a jq file to remove that a stored object holds raises
    :class:`~tai42_skeleton.template.errors.StoredObjectHeldError`; nothing is written then.
    """
    # A name conflict answers before the library check; put_template checks it again under its lock.
    await service.refuse_existing_template(doc.name, replace=replace)
    async with _file_write(doc.name, jq) as write:
        return await service.put_template(
            doc, replace=replace, jq_source=jq, before_write=write.commit, migration=migration, origin=origin
        )


@asynccontextmanager
async def _file_write(name: str, jq: str | None) -> AsyncIterator[LibraryWrite]:
    """The checked write of ``jq``, rendered as the acting principal, as template ``name``'s jq file, ``None`` for none.

    The principal's view of the library it makes is bound for the block.
    """
    file_id = template_file_id(name)
    copies = {} if jq is None else await rendered_library_files({file_id: jq})
    async with checked_library_write(lambda _stored: {file_id: copies.get(file_id)}) as write:
        if write.changes:
            yield write
            return
        # A write that leaves the stored library as it is pins none.
        async with bound_view(acting_owner()):
            yield write


async def uninstall_template(service: StatesService, name: str) -> None:
    """Delete the template ``name`` and its jq file through ``service``.

    Refused while the template is attached and while a stored object names its file; nothing is deleted then.
    """
    async with checked_library_write(lambda _stored: {template_file_id(name): None}) as write:
        await service.delete_template(name, before_delete=write.commit)


__all__ = ["install_template", "uninstall_template"]
