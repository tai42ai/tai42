"""The ownership reads a render's use check makes: one round trip for every stored id the render checks.

The app's resource manager renders over a recording store whose objects are stored files, their
records in a counting in-memory store, access control off.
"""

from __future__ import annotations

from collections.abc import Collection

import pytest
from tai42_contract.template import TemplatedText, TemplateNotFoundError

from tai42_skeleton.app.instance import app
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.template import ResourceManager

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, StoredFilesStorage, install_stored_file_ownership

pytestmark = pytest.mark.usefixtures("process_app_bound")


class _CountingRecords(MemoryStoredFileOwnership):
    """In-memory records that count every read of them, one per round trip."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        self.reads += 1
        return await super().get(resource_id)

    async def get_many(self, resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        self.reads += 1
        return {resource_id: self.records[resource_id] for resource_id in resource_ids if resource_id in self.records}


_TEMPLATES = {
    "t/page.j2": "P{% include 't/a.j2' %}{% include 't/b.j2' %}{% include 't/c.j2' %}",
    "t/a.j2": "A{% include 't/nested.j2' %}",
    "t/b.j2": "B",
    "t/c.j2": "C",
    "t/nested.j2": "N",
}


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> _CountingRecords:
    counting = install_stored_file_ownership(monkeypatch, _CountingRecords())
    store = StoredFilesStorage(counting)
    for path, text in _TEMPLATES.items():
        store.stage_stored_file(path, text.encode(), "text/plain")
    registry = StorageRegistry()
    registry._provider = store
    monkeypatch.setattr(app._serving_core, "_storage_registry", registry)
    monkeypatch.setattr(app, "_resource_manager_cache", None)
    set_ownership_gate(monkeypatch, enable=False)
    return counting


@pytest.fixture
def manager(records: _CountingRecords) -> ResourceManager:
    return app.storage.resource_manager


async def test_a_stored_render_with_includes_reads_its_records_once(manager, records) -> None:
    assert await manager.render_templated_text(TemplatedText(id="t/page.j2")) == "PANBC"
    records.reads = 0
    assert await manager.render_templated_text(TemplatedText(id="t/page.j2")) == "PANBC"
    assert records.reads == 1


async def test_a_stored_render_for_a_locale_reads_every_probe_and_the_closure_once(manager, records) -> None:
    assert await manager.render_templated_text(TemplatedText(id="t/page.j2"), ("fr-FR", "fr")) == "PANBC"
    records.reads = 0
    assert await manager.render_templated_text(TemplatedText(id="t/page.j2"), ("fr-FR", "fr")) == "PANBC"
    assert records.reads == 1


async def test_an_inline_render_with_includes_reads_its_records_once(manager, records) -> None:
    text = TemplatedText(content="I{% include 't/a.j2' %}{% include 't/b.j2' %}")
    assert await manager.render_templated_text(text) == "IANB"
    records.reads = 0
    assert await manager.render_templated_text(text) == "IANB"
    assert records.reads == 1


async def test_an_include_whose_record_is_gone_since_the_last_render_is_refused(manager, records) -> None:
    assert await manager.render_templated_text(TemplatedText(id="t/page.j2")) == "PANBC"
    del records.records["t/nested.j2"]
    with pytest.raises(TemplateNotFoundError, match=r": file t/nested.j2 does not exist \(deleted\)$"):
        await manager.render_templated_text(TemplatedText(id="t/page.j2"))
