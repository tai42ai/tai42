"""No stored file is written under the jq library's place; its own doors are its only writers.

A file written under ``jq-library`` past the library's doors would reach every jq program unverified, so every
stored-file write — the template and storage doors' uploads and a backup restore's row — refuses a key equal to or
under it with a ``400``, before any write. The library's files are no stored files: the general doors' deletes and
reads find no record of them, a ``404``, and leave them as they are.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.errors import OperationError

import tai42_skeleton.operations.storage as storage_ops
import tai42_skeleton.operations.templates as templates_ops
from tai42_skeleton.app import instance
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.backup.storage_section import _import_storage
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.template import ResourceManager

from .._fakes.bus import FakeBus
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .._fakes.stored_use import EveryStoredIdUsable
from ..template._manager_fixtures import _InMemoryStorage, _no_holders, _none_held_alone

_LIBRARY_FILE = "jq-library/files/base.jq"
_PLACE_KEYS = ["jq-library", "jq-library/files", _LIBRARY_FILE]
_REFUSAL = (
    r"under the jq library's place 'jq-library', which is written only through PUT /api/jq-library/files, "
    r"PUT /api/state-templates/\{name\}, DELETE /api/state-templates/\{name\} "
    r"and the jq_library section of POST /api/backup/import"
)

_WRITE_DOORS: dict[str, Callable[[str], Awaitable[object]]] = {
    "templates upload": lambda key: templates_ops.upload_template(key, "def base: 6;"),
    "storage upload": lambda key: storage_ops.upload_resource(key, content_text="def base: 6;"),
    "storage upload (base64)": lambda key: storage_ops.upload_resource(
        key, content_base64=base64.b64encode(b"def base: 6;").decode("ascii")
    ),
}

_RECORD_DOORS: dict[str, Callable[[str], Awaitable[object]]] = {
    "templates read": lambda key: templates_ops.get_template(key),
    "templates delete": lambda key: templates_ops.delete_template(key),
    "templates directory delete": lambda key: templates_ops.delete_template_dir(key),
    "storage delete": lambda key: storage_ops.delete_resource(key),
    "storage directory delete": lambda key: storage_ops.delete_dir(key),
}


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    set_ownership_gate(monkeypatch, enable=False)
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, records: MemoryStoredFileOwnership) -> _InMemoryStorage:
    store = _InMemoryStorage({_LIBRARY_FILE: "def base: 5;"})
    manager = ResourceManager(
        store,
        on_evicted=instance.app._fire_template_evicted,
        held_templates=_no_holders,
        held_alone=_none_held_alone,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    monkeypatch.setattr(instance.app._storage_registry, "_provider", store)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", manager)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    monkeypatch.setattr(tai42_app, "_impl", instance.app)
    return store


@pytest.mark.parametrize("key", _PLACE_KEYS)
@pytest.mark.parametrize("door", list(_WRITE_DOORS))
async def test_a_stored_file_write_door_refuses_the_jq_library_place(
    store: _InMemoryStorage, records: MemoryStoredFileOwnership, door: str, key: str
) -> None:
    with pytest.raises(BadRequestError, match=_REFUSAL) as excinfo:
        await _WRITE_DOORS[door](key)
    assert excinfo.value.status == 400
    assert store.items == {_LIBRARY_FILE: "def base: 5;"}
    assert records.records == {}


@pytest.mark.parametrize("key", _PLACE_KEYS)
async def test_a_restore_row_under_the_jq_library_place_is_refused_and_the_others_land(
    store: _InMemoryStorage, records: MemoryStoredFileOwnership, key: str
) -> None:
    ownership = StoredFileOwnership(owner="deployment").model_dump(mode="json")
    payload = {
        key: {"content_text": "def base: 6;", "content_type": None, "ownership": ownership},
        "notes/a.txt": {"content_text": "kept", "content_type": None, "ownership": ownership},
    }

    with import_mode("overwrite"):
        report = await _import_storage(payload)

    assert len(report.errors) == 1
    assert report.errors[0].startswith(f"template {key!r}: ")
    assert "under the jq library's place 'jq-library'" in report.errors[0]
    assert store.items == {_LIBRARY_FILE: "def base: 5;", "notes/a.txt": "kept"}
    assert set(records.records) == {"notes/a.txt"}


@pytest.mark.parametrize("key", _PLACE_KEYS)
@pytest.mark.parametrize("door", list(_RECORD_DOORS))
async def test_a_general_door_finds_no_stored_file_under_the_jq_library_place(
    store: _InMemoryStorage, door: str, key: str
) -> None:
    with pytest.raises(OperationError) as excinfo:
        await _RECORD_DOORS[door](key)
    assert excinfo.value.status == 404
    assert store.items == {_LIBRARY_FILE: "def base: 5;"}
    assert store.deleted == []


async def test_a_sibling_of_the_jq_library_place_is_written_as_any_key(store: _InMemoryStorage) -> None:
    await templates_ops.upload_template("jq-library-notes/a.jq", "def a: 1;")
    assert store.items["jq-library-notes/a.jq"] == "def a: 1;"
