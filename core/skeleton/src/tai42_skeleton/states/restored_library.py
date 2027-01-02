"""The jq library a restore of the ``states`` section leaves, which its rows' programs compose with."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_contract.app import tai42_app
from tai42_kit.utils.data.jq_library import JqLibrary

from tai42_skeleton.jq_library.holder import library_of
from tai42_skeleton.jq_library.places import template_file_id
from tai42_skeleton.jq_library.sources import library_sources
from tai42_skeleton.states.archived_rows import AttachmentRow, DeclarationRow, TemplateRow
from tai42_skeleton.states.service.functions import StoredAttachedPrograms, input_programs

if TYPE_CHECKING:
    from tai42_skeleton.states.service.service import StatesService

__all__ = ["restored_library"]


async def restored_library(
    service: StatesService,
    *,
    templates: Mapping[str, TemplateRow],
    declarations: Mapping[str, DeclarationRow],
    attachments: Sequence[tuple[AttachmentRow, TemplateRow]],
) -> JqLibrary:
    """The stored files' library with the rows of ``templates``, ``declarations`` and ``attachments`` written.

    ``attachments``, each with its template, are every attachment of the states ``declarations`` names. Raises
    :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` for a library that does not build.
    """
    sources = await library_sources(service)
    owners = {template_file_id(name): row.ownership for name, row in templates.items()}
    kept = [
        _of_written_template(one, templates.get(one.programs.template))
        for one in sources.attached
        if one.programs.state not in declarations
    ]
    written = [row.programs(template, declarations[row.state].ownership) for row, template in attachments]
    return await library_of(
        tai42_app.storage.resource_manager,
        replace(sources, templates={**sources.templates, **owners}, attached=[*kept, *written]),
    )


def _of_written_template(one: StoredAttachedPrograms, template: TemplateRow | None) -> StoredAttachedPrograms:
    """The stored attachment ``one`` with the programs and the owner of its ``template`` as written, if it is."""
    if template is None:
        return one
    programs = input_programs(template.body.get("template_jq"), template.programs)
    return replace(one, programs=replace(one.programs, programs=programs, owner=template.ownership.owner))
