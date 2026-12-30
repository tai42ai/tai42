"""The uploaded jq library files' rows in memory, behind every module of the library that reads or writes them."""

from __future__ import annotations

from collections.abc import Collection

import pytest
from tai42_kit.utils.data.jq_library import spelled_files

from tai42_skeleton.backup import jq_library_section
from tai42_skeleton.db import owned_rows
from tai42_skeleton.jq_library import own_set, ownership, sources, store, views, writes
from tai42_skeleton.jq_library.places import uploaded_file_key
from tai42_skeleton.jq_library.store import JqLibraryFile


def copy_of(text: str) -> str:
    """The copy a write of ``text``, a run of defs with no template in it, stores."""
    return spelled_files({"file": text})["file"]


class LibraryRows:
    """The rows by key."""

    def __init__(self) -> None:
        self.files: dict[str, JqLibraryFile] = {}

    def own(self, key: str, source: str, owner: str = "deployment", **fields: object) -> None:
        """Store the row of ``key``, typed as ``source``, as ``owner``'s."""
        self.files[key] = JqLibraryFile.model_validate({"key": key, "source": source, "owner": owner, **fields})

    def own_stored(self, items: dict[str, str]) -> None:
        """A row of the deployment's for each uploaded file among the stored ``items``, typed as it is stored."""
        for file_id, text in items.items():
            if (key := uploaded_file_key(file_id)) is not None:
                self.own(key, text)

    async def list(self) -> list[JqLibraryFile]:
        return [self.files[key] for key in sorted(self.files)]

    async def write(self, written: Collection[JqLibraryFile], deleted: Collection[str]) -> None:
        for key in deleted:
            self.files.pop(key, None)
        self.files.update({file.key: file for file in written})

    async def write_ownership(self, file: JqLibraryFile) -> bool:
        standing = self.files.get(file.key)
        if standing is None:
            return False
        self.files[file.key] = file.model_copy(update={"source": standing.source})
        return True


def install_library_rows(monkeypatch: pytest.MonkeyPatch) -> LibraryRows:
    """Serve the library's rows from memory, none stored, and answer them."""
    rows = LibraryRows()
    for module in (sources, own_set, views, ownership):
        monkeypatch.setattr(module, "list_library_files", rows.list)
    for module in (own_set, ownership, jq_library_section):
        monkeypatch.setattr(module, "write_library_files", rows.write)
    monkeypatch.setattr(ownership, "write_library_file_ownership", rows.write_ownership)
    monkeypatch.setattr(writes, "require_library_store", lambda: None)
    return rows


def no_library_rows_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the library's rows as a deployment with no skeleton database does, by the store's own functions."""
    for module in (sources, own_set, views, ownership):
        monkeypatch.setattr(module, "list_library_files", store.list_library_files)
    for module in (own_set, jq_library_section):
        monkeypatch.setattr(module, "write_library_files", store.write_library_files)
    monkeypatch.setattr(writes, "require_library_store", store.require_library_store)
    for module in (store, owned_rows):
        monkeypatch.setattr(module, "component_store_configured", lambda _component: False)


__all__ = ["LibraryRows", "copy_of", "install_library_rows", "no_library_rows_store"]
