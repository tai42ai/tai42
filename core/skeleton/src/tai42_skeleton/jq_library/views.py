"""The view of an uploaded jq library file its list answers."""

from __future__ import annotations

import asyncio
import logging

from tai42_contract.app import tai42_app
from tai42_contract.states.ownership import JqLibraryFileView

from tai42_skeleton.access_control.management import principal_display_names
from tai42_skeleton.jq_library.places import uploaded_file_id
from tai42_skeleton.jq_library.reads import stored_text
from tai42_skeleton.jq_library.store import list_library_files
from tai42_skeleton.ownership.check import acting_owns, records_in_reach

__all__ = ["library_file_views"]

logger = logging.getLogger(__name__)


async def library_file_views() -> list[JqLibraryFileView]:
    """The files in the acting principal's reach, in key order, each with its text as typed where it is theirs.

    A file whose copy is not stored is being deleted, or its write broke off: it is left out, named in the log.
    """
    files = await records_in_reach([(file.key, file) for file in await list_library_files()])
    if not files:
        return []
    manager = tai42_app.storage.resource_manager
    names = await principal_display_names()
    copies = await asyncio.gather(*(stored_text(manager, uploaded_file_id(key)) for key, _file in files))
    views: list[JqLibraryFileView] = []
    for (key, file), copy in zip(files, copies, strict=True):
        if copy is None:
            logger.warning("jq library file %r has no stored copy; it is left out of the list", key)
            continue
        views.append(
            JqLibraryFileView(
                key=key,
                text=copy,
                source=file.source if acting_owns(file) else None,
                owner=file.owner,
                owner_display_name=names.get(file.owner, file.owner),
                enabled=file.enabled,
                transferred_by=file.transferred_by,
                transferred_at=file.transferred_at,
            )
        )
    return views
