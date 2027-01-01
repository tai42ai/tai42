"""The ``storage`` backup section carries an installed skill's files as it carries every stored file.

A restore passes no door, so the installed skills' place takes its rows as the installer writes
them: written again in overwrite mode, left as they stand in skip mode, each record as the backup
holds it; a row under the platform's reserved prefix is still refused.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.backup import storage_section
from tai42_skeleton.backup.registry import BackupMode, import_mode
from tai42_skeleton.marketplace.skill_files import INSTALLED_SKILLS_DIR_ID
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX
from tai42_skeleton.template import ResourceManager

from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates

_SKILL_DIR = f"{INSTALLED_SKILLS_DIR_ID}/notes-skill/1.0.0"
_SKILL_MD = f"{_SKILL_DIR}/SKILL.md"
_SKILL_SCRIPT = f"{_SKILL_DIR}/scripts/count.py"
_INSTALLED: dict[str, tuple[bytes, str | None]] = {
    _SKILL_MD: (b"# Notes\n", "text/markdown"),
    _SKILL_SCRIPT: (b"print(1)\n", "text/x-python"),
}
_INSTALLED_RECORD = StoredFileOwnership(owner="deployment", visibility="shared", shared_with="*")


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


def _serving(store: InMemoryBytesStorage, monkeypatch: pytest.MonkeyPatch):
    """Make ``store`` the app's provider and bind its resource manager for the block."""
    monkeypatch.setattr(instance.app._storage_registry, "_provider", store)
    manager = ResourceManager(
        store,
        on_evicted=lambda _: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    return tai42_app.bound(SimpleNamespace(storage=SimpleNamespace(resource_manager=manager)))


async def _exported_installed_skill(records: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch) -> dict:
    source = InMemoryBytesStorage()
    for key, (data, content_type) in _INSTALLED.items():
        source.put(key, data, content_type)
        records.own(key, "deployment", visibility="shared", shared_with="*")
    with _serving(source, monkeypatch):
        return await storage_section._export_storage()


async def test_an_installed_skill_s_files_are_exported_with_their_records(
    records: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = await _exported_installed_skill(records, monkeypatch)

    assert sorted(payload) == sorted(_INSTALLED)
    for key, (data, content_type) in _INSTALLED.items():
        assert payload[key]["content_text"] == data.decode()
        assert payload[key]["content_type"] == content_type
        assert StoredFileOwnership.model_validate(payload[key]["ownership"]) == _INSTALLED_RECORD


@pytest.mark.parametrize(
    ("mode", "kept"),
    [("overwrite", False), ("skip", True)],
)
async def test_a_restore_writes_an_installed_skill_s_rows_again_or_leaves_them_per_mode(
    records: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, mode: BackupMode, kept: bool
) -> None:
    payload = await _exported_installed_skill(records, monkeypatch)
    live_record = StoredFileOwnership(owner="deployment")
    records.records.clear()
    records.own(_SKILL_MD, "deployment")
    target = InMemoryBytesStorage()
    target.put(_SKILL_MD, b"live", "text/markdown")
    reserved = f"{STORED_FILE_RECORDS_PREFIX}{_SKILL_MD}"
    payload[reserved] = payload[_SKILL_MD]

    with _serving(target, monkeypatch), import_mode(mode):
        report = await storage_section._import_storage(payload)

    assert report.errors == [
        f"template {reserved!r}: key {reserved} is under the platform's reserved prefix {STORED_FILE_RECORDS_PREFIX}"
    ]
    assert target.items[_SKILL_SCRIPT] == _INSTALLED[_SKILL_SCRIPT][0]
    assert records.records[_SKILL_SCRIPT] == _INSTALLED_RECORD
    if kept:
        assert (report.created, report.updated, report.details["skipped_existing"]) == (1, 0, 1)
        assert target.items[_SKILL_MD] == b"live"
        assert records.records[_SKILL_MD] == live_record
    else:
        assert (report.created, report.updated) == (1, 1)
        assert target.items[_SKILL_MD] == _INSTALLED[_SKILL_MD][0]
        assert records.records[_SKILL_MD] == _INSTALLED_RECORD
    assert reserved not in target.items
