"""The general store write doors refuse the jq library's place; its own doors are its only writers.

A file written under ``jq-library`` past the library's doors would reach every jq program unverified, so the six
write doors of the template and storage operations refuse a key equal to or under it, before any read or write;
the read doors still read the library files.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable

import pytest
from tai42_contract.app import tai42_app

import tai42_skeleton.operations.storage as storage_ops
import tai42_skeleton.operations.templates as templates_ops
from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.template import ResourceManager

from .._fakes.bus import FakeBus
from ..template._manager_fixtures import _InMemoryStorage, _no_holders, _no_write_refusals

_LIBRARY_FILE = "jq-library/files/base.jq"

_WRITE_DOORS: dict[str, Callable[[str], Awaitable[object]]] = {
    "templates upload": lambda key: templates_ops.upload_template(key, "def base: 6;"),
    "templates delete": lambda key: templates_ops.delete_template(key),
    "templates directory delete": lambda key: templates_ops.delete_template_dir(key),
    "storage upload": lambda key: storage_ops.upload_resource(key, content_text="def base: 6;"),
    "storage upload (base64)": lambda key: storage_ops.upload_resource(
        key, content_base64=base64.b64encode(b"def base: 6;").decode("ascii")
    ),
    "storage delete": lambda key: storage_ops.delete_resource(key),
    "storage directory delete": lambda key: storage_ops.delete_dir(key),
}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _InMemoryStorage:
    store = _InMemoryStorage({_LIBRARY_FILE: "def base: 5;"})
    manager = ResourceManager(
        store,
        on_evicted=instance.app._fire_template_evicted,
        held_templates=_no_holders,
        write_refused_by=_no_write_refusals,
    )
    monkeypatch.setattr(instance.app._storage_registry, "_provider", store)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", manager)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    monkeypatch.setattr(tai42_app, "_impl", instance.app)
    return store


@pytest.mark.parametrize("key", ["jq-library", "jq-library/files", _LIBRARY_FILE])
@pytest.mark.parametrize("door", list(_WRITE_DOORS))
async def test_a_general_write_door_refuses_the_jq_library_place(store: _InMemoryStorage, door: str, key: str) -> None:
    with pytest.raises(BadRequestError, match=r"under the jq library's place 'jq-library'") as excinfo:
        await _WRITE_DOORS[door](key)
    assert excinfo.value.status == 400
    assert store.items == {_LIBRARY_FILE: "def base: 5;"}
    assert store.deleted == []
    assert store.deleted_dirs == []


async def test_a_sibling_of_the_jq_library_place_is_written_as_any_key(store: _InMemoryStorage) -> None:
    await templates_ops.upload_template("jq-library-notes/a.jq", "def a: 1;")
    assert store.items["jq-library-notes/a.jq"] == "def a: 1;"


async def test_the_read_doors_still_read_a_jq_library_file(store: _InMemoryStorage) -> None:
    assert (await templates_ops.get_template(_LIBRARY_FILE))["content"] == "def base: 5;"
