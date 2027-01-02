"""The app's jq library over the real use check: access control on, the stored files' records in memory."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from tai42_kit.utils.data.jq_library_testing import provider_bound

from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.jq_library.holder import StoredJqLibrary

from .._fakes.gated_stored_files import stage_gated_stored_files
from .._fakes.jq_library_rows import LibraryRows, install_library_rows
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership


@dataclass(frozen=True)
class GatedLibrary:
    """The app's library holder, the provider its files are stored on, the stored files' records and its own files'."""

    holder: StoredJqLibrary
    provider: InMemoryBytesStorage
    records: MemoryStoredFileOwnership
    rows: LibraryRows


@pytest.fixture
def gated_library(monkeypatch: pytest.MonkeyPatch, process_app_bound: TaiMCP) -> Iterator[GatedLibrary]:
    """The app's library, bound as the kit's library provider, over the gated store."""
    records = stage_gated_stored_files(monkeypatch)
    rows = install_library_rows(monkeypatch)
    provider = process_app_bound.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    holder = process_app_bound._jq_library
    with provider_bound(holder):
        yield GatedLibrary(holder, provider, records, rows)
