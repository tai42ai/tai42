"""The app's jq library over the real use check: access control on, the stored files' records in memory."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from tai42_kit.utils.data.jq_library import JqLibraryProvider, bind_library_provider

from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.jq_library import StoredJqLibrary

from .._fakes.gated_stored_files import stage_gated_stored_files
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership


@dataclass(frozen=True)
class GatedLibrary:
    """The app's library holder, the provider its files are stored on and the stored files' records."""

    holder: StoredJqLibrary
    provider: InMemoryBytesStorage
    records: MemoryStoredFileOwnership

    def store_library_file(self, file_id: str, text: str) -> None:
        """Store the library file ``file_id`` holding ``text``, a platform object no record names."""
        self.provider.put(file_id, text.encode("utf-8"))

    def loads_of(self, file_id: str) -> int:
        """How many times the provider loaded ``file_id``'s text."""
        return self.provider.calls.count(("load", file_id))


@pytest.fixture
def gated_library(monkeypatch: pytest.MonkeyPatch, process_app_bound: TaiMCP) -> Iterator[GatedLibrary]:
    """The app's library, bound as the kit's library provider, over the gated store."""
    records = stage_gated_stored_files(monkeypatch)
    provider = process_app_bound.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    holder = process_app_bound._jq_library
    replaced: JqLibraryProvider = bind_library_provider(holder)
    try:
        yield GatedLibrary(holder, provider, records)
    finally:
        bind_library_provider(replaced)
