"""What the stored library is built of beside its files' texts: whose each file is, and the stored attachments."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_contract.ownership import OwnedRecord
from tai42_contract.states.ownership import StateTemplateOwnership

from tai42_skeleton.jq_library.places import template_file_id, uploaded_file_id
from tai42_skeleton.jq_library.store import JqLibraryFile, list_library_files

if TYPE_CHECKING:
    from tai42_skeleton.states.service.functions import StoredAttachedPrograms
    from tai42_skeleton.states.service.service import StatesService

__all__ = ["LibrarySources", "library_sources"]


@dataclass(frozen=True)
class LibrarySources:
    """The records of the library's files, each by its file's id, and the attachments its functions are made of."""

    files: Mapping[str, JqLibraryFile]
    """The uploaded files."""
    templates: Mapping[str, StateTemplateOwnership]
    """The state templates, whether or not a template has a jq file."""
    attached: Sequence[StoredAttachedPrograms]

    @property
    def records(self) -> dict[str, OwnedRecord]:
        """Whose each file is; a stored object no record is of is no file of the library."""
        return {**self.files, **self.templates}


async def library_sources(states: StatesService) -> LibrarySources:
    """The records and the attachments as stored, the states' read through ``states``."""
    return LibrarySources(
        files={uploaded_file_id(file.key): file for file in await list_library_files()},
        templates={template_file_id(name): record for name, record in await states.template_ownership()},
        attached=await states.attached_programs(),
    )
