"""Every platform door that writes the template store drops the stale render state of the ids it wrote.

A render remembers the ids storage answered "not found" for (a locale variant, an
``{% include %}`` target, a bare id) and keeps compiled entries by id. Each door below
writes the store the template manager reads, on this worker, through the platform; the
next render must see the write — a remembered-absent id is forgotten and a compiled entry
is dropped — on this worker and, through the ``evict_template`` / ``clear_template_cache``
fleet op the door broadcasts, on every other worker. Driven against a REAL
:class:`ResourceManager` over an in-memory provider, installed on the app the doors read.

The doors: the templates operations (upload, delete, directory delete), the storage
operations (text upload, base64 upload, delete, directory delete), the backup restore of
the storage section, and the fleet op a sibling worker applies.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.template import TemplatedText, TemplateNotFoundError

import tai42_skeleton.operations.storage as storage_ops
import tai42_skeleton.operations.templates as templates_ops
from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import LocalApplyResult, OpOutcome
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.backup.registry import BackupRegistry
from tai42_skeleton.backup.sections import register_core_sections
from tai42_skeleton.operations.backup import import_backup
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.template import ResourceManager

from .._fakes.bus import FakeBus
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_file_ownership import install_stored_file_ownership, records_of
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_templates


def _install(
    monkeypatch: pytest.MonkeyPatch, items: dict[str, str], bus: FakeBus
) -> tuple[ResourceManager, InMemoryBytesStorage]:
    """Install ``items`` as the app's storage provider and a real manager over it on the app the doors read."""
    store = InMemoryBytesStorage.of_texts(items)
    manager = ResourceManager(
        store,
        on_evicted=instance.app._fire_template_evicted,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
    monkeypatch.setattr(instance.app._storage_registry, "_provider", store)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", manager)
    monkeypatch.setattr(instance.app, "_bus", bus)
    monkeypatch.setattr(tai42_app, "_impl", instance.app)
    install_stored_file_ownership(monkeypatch, records_of(items))
    set_ownership_gate(monkeypatch, enable=False)
    return manager, store


async def _templates_upload(_monkeypatch: pytest.MonkeyPatch) -> None:
    await templates_ops.upload_template("welcome@he", "shalom")


async def _storage_upload_text(_monkeypatch: pytest.MonkeyPatch) -> None:
    await storage_ops.upload_resource("welcome@he", content_text="shalom")


async def _storage_upload_base64(_monkeypatch: pytest.MonkeyPatch) -> None:
    await storage_ops.upload_resource("welcome@he", content_base64=base64.b64encode(b"shalom").decode("ascii"))


async def _backup_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = BackupRegistry()
    register_core_sections(registry)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(backup=registry, storage=instance.app.storage))
    result = await import_backup(
        {
            "version": 1,
            "sections": {
                "storage": {
                    "welcome@he": {"content_text": "shalom", "content_type": None, "ownership": {"owner": "deployment"}}
                }
            },
        },
        ["storage"],
    )
    monkeypatch.setattr(tai42_app, "_impl", instance.app)
    assert result.ok, result


_CREATING_DOORS: dict[str, tuple[Callable[[pytest.MonkeyPatch], Awaitable[None]], dict[str, object]]] = {
    "templates upload": (_templates_upload, {"op": "evict_template", "path": "welcome@he"}),
    "storage upload (text)": (_storage_upload_text, {"op": "evict_template", "path": "welcome@he"}),
    "storage upload (base64)": (_storage_upload_base64, {"op": "evict_template", "path": "welcome@he"}),
    "backup restore": (_backup_restore, {"op": "clear_template_cache"}),
}


@pytest.mark.parametrize("door", list(_CREATING_DOORS))
async def test_a_variant_created_through_the_door_is_rendered_next(monkeypatch: pytest.MonkeyPatch, door: str) -> None:
    bus = FakeBus(remotes=["serve-w1"])
    manager, _store = _install(monkeypatch, {"welcome": "default"}, bus)
    assert (
        await manager.render_templated_text(TemplatedText(id="welcome"), ("he-IL", "he")) == "default"
    )  # the variants are remembered absent

    write, fleet_op = _CREATING_DOORS[door]
    await write(monkeypatch)

    assert await manager.render_templated_text(TemplatedText(id="welcome"), ("he-IL", "he")) == "shalom"
    # Every other worker is told to drop the same state.
    assert [call[0] for call in bus.publish_calls] == [fleet_op]


@pytest.mark.parametrize("door", ["templates upload", "storage upload (text)", "storage upload (base64)"])
async def test_an_include_target_created_through_the_door_is_rendered_next(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    manager, store = _install(monkeypatch, {"page": "[{% include 'welcome@he' ignore missing %}]"}, FakeBus())
    assert (
        await manager.render_templated_text(TemplatedText(id="page")) == "[]"
    )  # the include target is remembered absent
    manager.evict_compiled("page")  # recompile the page so only the include target's state decides

    await _CREATING_DOORS[door][0](monkeypatch)

    assert store.items["welcome@he"] == b"shalom"
    assert await manager.render_templated_text(TemplatedText(id="page")) == "[shalom]"


async def test_a_bare_id_created_through_the_storage_door_after_a_failed_render_is_rendered_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _store = _install(monkeypatch, {}, FakeBus())
    with pytest.raises(TemplateNotFoundError):
        await manager.render_templated_text(TemplatedText(id="welcome@he"))

    await storage_ops.upload_resource("welcome@he", content_text="shalom")

    assert await manager.render_templated_text(TemplatedText(id="welcome@he")) == "shalom"


async def _templates_delete(_monkeypatch: pytest.MonkeyPatch) -> None:
    await templates_ops.delete_template("dir/welcome")


async def _storage_delete(_monkeypatch: pytest.MonkeyPatch) -> None:
    await storage_ops.delete_resource("dir/welcome")


async def _templates_delete_dir(_monkeypatch: pytest.MonkeyPatch) -> None:
    await templates_ops.delete_template_dir("dir")


async def _storage_delete_dir(_monkeypatch: pytest.MonkeyPatch) -> None:
    await storage_ops.delete_dir("dir")


_DELETING_DOORS: dict[str, tuple[Callable[[pytest.MonkeyPatch], Awaitable[None]], dict[str, object]]] = {
    "templates delete": (_templates_delete, {"op": "evict_template", "path": "dir/welcome"}),
    "storage delete": (_storage_delete, {"op": "evict_template", "path": "dir/welcome"}),
    "templates directory delete": (_templates_delete_dir, {"op": "evict_template", "path": "dir", "prefix": True}),
    "storage directory delete": (_storage_delete_dir, {"op": "evict_template", "path": "dir", "prefix": True}),
}


@pytest.mark.parametrize("door", list(_DELETING_DOORS))
async def test_a_template_deleted_through_the_door_is_not_rendered_next(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    bus = FakeBus(remotes=["serve-w1"])
    manager, _store = _install(monkeypatch, {"dir/welcome": "hello"}, bus)
    assert await manager.render_templated_text(TemplatedText(id="dir/welcome")) == "hello"  # compiled and cached

    delete, fleet_op = _DELETING_DOORS[door]
    await delete(monkeypatch)

    with pytest.raises(TemplateNotFoundError):
        await manager.render_templated_text(TemplatedText(id="dir/welcome"))
    assert [call[0] for call in bus.publish_calls] == [fleet_op]


async def test_a_storage_door_write_that_fails_publishes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = FakeBus(remotes=["serve-w1"])
    _install(monkeypatch, {}, bus)

    with pytest.raises(RecordOutOfReachError):
        await storage_ops.delete_resource("missing")
    with pytest.raises(storage_ops.NotFoundError):
        await storage_ops.delete_dir("missing")

    assert bus.publish_calls == []


async def test_the_storage_upload_door_applies_locally_then_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = FakeBus(remotes=["serve-w1"])
    _install(monkeypatch, {}, bus)

    assert await storage_ops.upload_resource("welcome@he", content_text="shalom") == {
        "id": "welcome@he",
        "stored": True,
    }

    assert bus.publish_calls == [
        (
            {"op": "evict_template", "path": "welcome@he"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload=None),
        )
    ]


async def test_a_sibling_applying_the_fleet_op_renders_the_created_variant(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, store = _install(monkeypatch, {"welcome": "default"}, FakeBus())
    assert await manager.render_templated_text(TemplatedText(id="welcome"), ("he",)) == "default"

    # Another worker wrote the store through a door and broadcast the op this worker applies.
    store.items["welcome@he"] = b"shalom"
    await instance.app._apply_bus_op({"op": "evict_template", "path": "welcome@he"}, deadline=1e9)

    assert await manager.render_templated_text(TemplatedText(id="welcome"), ("he",)) == "shalom"
