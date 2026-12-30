"""The jq library's files in and out of a backup archive.

The library is one thing: its files — the uploaded files and every state template's jq file — are checked together
before any is written. The storage section carries the stored files alone, and
the library's files are none. The backup section that carries the library reads its files with :func:`export_files`,
each under its key relative to the library place, and restores them through the one checked library write, with
:class:`ArchivedLibraryFiles` as that write's changes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND, STATE_TEMPLATE_KIND, JqLibraryFileOwnership
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.jq_library.places import (
    LIBRARY_DIR_ID,
    check_library_file_ids,
    place_file_id,
    template_name,
    uploaded_file_key,
)
from tai42_skeleton.jq_library.reads import listed_file_text, stored_ids
from tai42_skeleton.jq_library.sources import library_sources
from tai42_skeleton.jq_library.store import JqLibraryFile
from tai42_skeleton.jq_library.writes import JqLibraryChanges, StoredLibraryFiles, checked_library_files
from tai42_skeleton.ownership.owner_write import records_held
from tai42_skeleton.ownership.record_lock import lock_owned_records

_PLACE_PREFIX = f"{LIBRARY_DIR_ID}/"


class _TemplateFileEntry(BaseModel):
    """A state template's jq file in the archive: the copy the library builds from; the rest is its template's."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str


class _UploadedFileEntry(_TemplateFileEntry):
    """An uploaded file in the archive: its copy, its text as typed and whose it is."""

    source: str
    ownership: JqLibraryFileOwnership


async def export_files() -> dict[str, dict[str, Any]]:
    """Every library file's entry under its key relative to the library place; none without a provider.

    A file under the place that is no ``.jq`` file, or a file that is not UTF-8 text, refuses the export as it
    refuses the library. An uploaded file whose copy is not stored refuses the export alone.
    """
    from tai42_skeleton.app import instance

    manager = tai42_app.storage.resource_manager
    if not manager.has_provider:
        return {}
    sources = await library_sources(instance.app._states_service)
    stored = await stored_ids(manager, LIBRARY_DIR_ID)
    check_library_file_ids(stored)
    entries: dict[str, _TemplateFileEntry] = {
        file_id: _TemplateFileEntry(text=await listed_file_text(manager, file_id))
        for file_id in sources.templates.keys() & stored
    }
    for file_id, file in sources.files.items():
        entries[file_id] = _UploadedFileEntry(
            text=await listed_file_text(manager, file_id),
            source=file.source,
            ownership=JqLibraryFileOwnership.model_validate(
                file.model_dump(include=set(JqLibraryFileOwnership.model_fields))
            ),
        )
    return {
        file_id.removeprefix(_PLACE_PREFIX): entry.model_dump(mode="json") for file_id, entry in sorted(entries.items())
    }


def _entry(key: str, raw: object) -> _TemplateFileEntry:
    """The archived entry of the library file ``key``; one of another shape raises ``ValueError`` naming it."""
    model = _TemplateFileEntry if template_name(place_file_id(key)) is not None else _UploadedFileEntry
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"jq library file {key!r}: {refusals_text(model, exc)}") from exc


class ArchivedLibraryFiles:
    """Archived library files, as the changes their restore makes of the stored library.

    ``overwrite`` writes every archived file; otherwise only the files the store does not hold. Nothing is deleted.
    """

    def __init__(self, files: object, *, overwrite: bool) -> None:
        """Read ``files``, each key relative to the library place; a bad shape raises ``TypeError``/``ValueError``."""
        if not isinstance(files, Mapping):
            raise TypeError("'files' must be an object of key to jq library file")
        entries = {key: _entry(key, raw) for key, raw in files.items()}
        texts = checked_library_files({key: entry.text for key, entry in entries.items()})
        self.files = {place_file_id(key): text for key, text in texts.items()}
        self.records: dict[str, JqLibraryFile] = {}
        """The archived records of the uploaded files, by file id."""
        for key, entry in entries.items():
            file_id = place_file_id(key)
            uploaded = uploaded_file_key(file_id)
            if isinstance(entry, _UploadedFileEntry) and uploaded is not None:
                self.records[file_id] = JqLibraryFile(**entry.ownership.model_dump(), key=uploaded, source=entry.source)
        self.overwrite = overwrite
        self.stored: frozenset[str] = frozenset()
        """The archived files the store held when the write listed it."""

    def changes(self, stored: StoredLibraryFiles) -> JqLibraryChanges:
        """The changes of the restore against the ``stored`` files, recording which archived files are stored."""
        self.stored = frozenset(file_id for file_id in self.files if file_id in stored.ids)
        return {file_id: text for file_id, text in self.files.items() if self.overwrite or file_id not in stored.ids}

    def records_to_store(self, stored: Mapping[str, JqLibraryFile]) -> list[JqLibraryFile]:
        """The archived records the restore writes, those of ``stored`` that stand as archived left out."""
        return [
            record
            for file_id, record in self.records.items()
            if (self.overwrite or file_id not in self.stored) and stored.get(file_id) != record
        ]

    @asynccontextmanager
    async def held(self) -> AsyncIterator[None]:
        """Hold the record of each archived file, an uploaded file's or a template's, under its lock for the body."""
        templates = [name for file_id in self.files if (name := template_name(file_id)) is not None]
        async with records_held(STATE_TEMPLATE_KIND, templates) as share:
            if share is not None:
                keys = [record.key for record in self.records.values()]
                await lock_owned_records(share.connection, JQ_LIBRARY_FILE_KIND.key, keys)
            yield


__all__ = ["ArchivedLibraryFiles", "export_files"]
