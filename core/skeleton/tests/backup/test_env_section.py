"""A restore's settings naming a stored file are read against the files the target holds.

The ``env`` section restores before ``storage``: a setting naming a file of the same backup
restores once the ``storage`` section has landed; one naming a file the target holds private, or
shared with named principals, has the env section refused with nothing of it written.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app.build import build_app
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.operations import backup as backup_ops
from tai42_skeleton.storage.ownership import StoredFileOwnership

from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .._fakes.templated_setting import PROMPT_ENV, prompted_settings_registered
from .._worker_bus import disable_bus
from ..config.fake_pipeline import FakeConfigStore, _service

pytestmark = pytest.mark.usefixtures("writer_exit_edge")


class _Restore:
    """The deployment a backup restores into: its stored files' records and its stored env."""

    def __init__(self, records: MemoryStoredFileOwnership) -> None:
        self.records = records
        self.store = FakeConfigStore(manifest={"mcp": []}, env={})


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Restore]:
    disable_bus(monkeypatch)
    with prompted_settings_registered(), tai42_app.bound(build_app()):
        restore = _Restore(stage_gated_stored_files(monkeypatch))

        def from_app(cls: type[ConfigService]) -> ConfigService:
            service, _admin, _bus = _service(restore.store)
            return service

        monkeypatch.setattr(ConfigService, "from_app", classmethod(from_app))
        yield restore


def _file_row(**ownership: object) -> dict[str, object]:
    record = StoredFileOwnership(owner="x", **ownership)  # pyright: ignore[reportArgumentType]
    return {"content_text": ".", "content_type": None, "ownership": record.model_dump(mode="json")}


def _document(storage: dict[str, object], env: dict[str, str]) -> dict[str, object]:
    return {"version": 1, "sections": {"storage": storage, "env": env}}


_NAMES_THE_FILE = {PROMPT_ENV: json.dumps({"id": "x/prompt"}), "OTHER_KEY": "v"}


async def test_a_setting_restores_once_the_file_it_names_shared_with_everyone_has(target: _Restore) -> None:
    document = _document({"x/prompt": _file_row(visibility="shared", shared_with="*")}, _NAMES_THE_FILE)

    stored = await backup_ops.import_backup(document, ["storage"])
    result = await backup_ops.import_backup(document, ["env"])

    assert stored.ok is True, stored.sections
    assert stored.sections["storage"].created == 1
    assert result.ok is True, result.sections
    assert target.store.env == _NAMES_THE_FILE


async def test_a_setting_naming_a_file_the_archive_holds_private_is_refused_and_none_of_the_env_is_written(
    target: _Restore,
) -> None:
    document = _document({"x/prompt": _file_row()}, _NAMES_THE_FILE)

    stored = await backup_ops.import_backup(document, ["storage"])
    result = await backup_ops.import_backup(document, ["env"])

    assert stored.ok is True, stored.sections
    assert result.ok is False
    assert result.sections["env"].errors == [
        f"setting {PROMPT_ENV} names file x/prompt, which is not shared with everyone"
    ]
    assert target.store.env == {}


async def test_a_setting_naming_a_file_the_target_holds_shared_with_named_principals_is_refused(
    target: _Restore,
) -> None:
    stage_stored_file(target.records, "x/prompt", ".", owner="x", visibility="shared", shared_with=["q"])

    result = await backup_ops.import_backup({"version": 1, "sections": {"env": _NAMES_THE_FILE}}, ["env"])

    assert result.sections["env"].errors == [
        f"setting {PROMPT_ENV} names file x/prompt, which is not shared with everyone"
    ]
    assert target.store.env == {}
