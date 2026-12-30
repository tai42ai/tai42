"""The payload of an archived jq library."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_contract.states.ownership import JqLibraryFileOwnership


def archived_file(text: str, *, source: str | None = None, owner: str = "deployment", **fields: Any) -> dict[str, Any]:
    """An uploaded file's archived entry: ``owner``'s, typed as ``source``, or as its copy where none is given."""
    ownership = JqLibraryFileOwnership.model_validate({"owner": owner, **fields})
    return {
        "text": text,
        "source": text if source is None else source,
        "ownership": ownership.model_dump(mode="json"),
    }


def archived_library(files: Mapping[str, str | dict[str, Any]]) -> dict[str, Any]:
    """The section's payload of ``files``, by key; a text alone is the copy of a template's file or of an upload."""
    return {
        "version": 4,
        "files": {
            key: entry
            if isinstance(entry, dict)
            else ({"text": entry} if key.startswith("state-templates/") else archived_file(entry))
            for key, entry in files.items()
        },
    }


__all__ = ["archived_file", "archived_library"]
