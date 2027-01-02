"""The installed skills' place is written by the marketplace's doors and the backup import's storage
restore alone: every mutating act of the storage and the template families on a key under it, or on
the place itself, is refused, and its files read as any stored file's."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.storage import StoredObject
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.marketplace.skill_files import INSTALLED_SKILLS_DIR_ID
from tai42_skeleton.operations import storage as storage_ops
from tai42_skeleton.operations import templates as templates_ops
from tai42_skeleton.operations.errors import BadRequestError

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership

_ITEM_DIR = f"{INSTALLED_SKILLS_DIR_ID}/notes-skill"
_SKILL_FILE = f"{_ITEM_DIR}/1.0.0/SKILL.md"
_SKILL_TEXT = "# Notes\n"

_DOORS: dict[str, Callable[[str], Awaitable[Any]]] = {
    "storage upload": lambda key: storage_ops.upload_resource(key, content_text="over"),
    "storage delete": storage_ops.delete_resource,
    "storage directory delete": storage_ops.delete_dir,
    "storage share": lambda key: storage_ops.share_resource(key, "*"),
    "storage unshare": storage_ops.unshare_resource,
    "template upload": lambda key: templates_ops.upload_template(key, "over"),
    "template delete": templates_ops.delete_template,
    "template directory delete": templates_ops.delete_template_dir,
}


def _refusal(key: str) -> str:
    return (
        f"'{key}' is under the installed skills' place '.tai42-skills', which is written only through "
        "POST /api/marketplace/install, /update, /upgrade-all, /uninstall "
        "and the storage section of POST /api/backup/import"
    )


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """The store holding one installed skill's file: the deployment's, shared with everyone."""
    records = stage_gated_stored_files(monkeypatch)
    stage_stored_file(records, _SKILL_FILE, _SKILL_TEXT, owner="deployment", visibility="shared", shared_with="*")
    return records


def _objects() -> dict[str, StoredObject]:
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    return provider.stored_objects()


async def _as_deployment(act: Callable[[], Awaitable[Any]]) -> Any:
    with bound_caller_identity("deployment"):
        return await act()


@pytest.mark.parametrize("door", list(_DOORS))
@pytest.mark.parametrize("key", [INSTALLED_SKILLS_DIR_ID, _ITEM_DIR, _SKILL_FILE])
async def test_every_mutating_door_refuses_a_key_under_the_place_and_changes_nothing(
    files: MemoryStoredFileOwnership, door: str, key: str
) -> None:
    records_before = dict(files.records)
    objects_before = _objects()

    with pytest.raises(BadRequestError) as caught:
        await _as_deployment(lambda: _DOORS[door](key))

    assert caught.value.message == _refusal(key)
    assert files.records == records_before
    assert _objects() == objects_before


async def test_a_sibling_key_beside_the_place_is_written_as_any_key(files: MemoryStoredFileOwnership) -> None:
    sibling = f"{INSTALLED_SKILLS_DIR_ID}-notes/a.md"

    await _as_deployment(lambda: storage_ops.upload_resource(sibling, content_text="mine"))
    await _as_deployment(lambda: templates_ops.upload_template(f"{sibling}.j2", "mine"))

    assert {sibling, f"{sibling}.j2"} <= set(files.records)
    await _as_deployment(lambda: storage_ops.delete_resource(sibling))
    assert sibling not in files.records


async def test_the_read_doors_read_an_installed_skill_s_file(files: MemoryStoredFileOwnership) -> None:
    with bound_caller_identity("alice"):
        stat = await storage_ops.stat_resource(_SKILL_FILE)
        read = await storage_ops.read_resource(_SKILL_FILE)
        template = await templates_ops.get_template(_SKILL_FILE)
        rendered = await templates_ops.render_template(TemplatedText(id=_SKILL_FILE))

    assert stat["id"] == _SKILL_FILE
    assert read["content"] == _SKILL_TEXT
    assert template["content"] == _SKILL_TEXT
    assert rendered == {"rendered": _SKILL_TEXT.rstrip("\n")}
