"""A stored text another held text includes, at any depth, is held by that text's holders.

A holder names a text by id; that text reads every text it includes, extends or imports by a
literal name, and those read theirs. Deleting any of them breaks the holder's render, so the delete
is refused with the holders of every stored text that reaches the deleted one, as a delete of the
named text itself is.
"""

from __future__ import annotations

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.tools import ReferenceHolder

import tai42_skeleton.operations.storage as storage_ops
import tai42_skeleton.operations.templates as templates_ops
from tai42_skeleton.app import instance
from tai42_skeleton.operations import state_templates as state_templates_ops
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.tools import holder_kinds

from .._fakes.owned_records import FixtureRecord, registered_records
from .._fakes.stored_programs import InstalledPrograms, install_stored_programs

pytestmark = pytest.mark.usefixtures("admin_caller")

_TOP = "programs/top.jq"
_PART_A = "parts/a.jq"
_PART_B = "parts/b.jq"
_LOOSE = "parts/loose.jq"
_BLOB = "media/blob.bin"
_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}


@pytest.fixture
async def installed(monkeypatch: pytest.MonkeyPatch) -> InstalledPrograms:
    """State template ``t`` reads ``_TOP``, which includes ``_PART_A``, which includes ``_PART_B``."""
    programs = install_stored_programs(
        monkeypatch,
        {
            _TOP: f'{{% include "{_PART_A}" %}}',
            _PART_A: f'{{% include "{_PART_B}" %}}',
            _PART_B: "(.ledger // []) | length > 0",
            _LOOSE: "true",
            _BLOB: "",
        },
    )
    programs.store.items[_BLOB] = b"\xff\xfe"
    await state_templates_ops.put_state_template(
        "t", {"schema": _SCHEMA, "template_jq": {"top": {"purpose": "input", "jq": {"id": _TOP}}}}
    )
    return programs


@pytest.mark.parametrize("path", [_PART_A, _PART_B])
async def test_a_text_a_held_text_includes_at_any_depth_is_held(installed: InstalledPrograms, path: str) -> None:
    with pytest.raises(ConflictError) as caught:
        await templates_ops.delete_template(path)

    assert f"file {path} cannot be deleted — held by:" in str(caught.value)
    assert f"state template 't' names '{_TOP}' at template_jq.top.jq" in str(caught.value)
    assert path in installed.store.items


async def test_a_directory_holding_an_included_text_is_held(installed: InstalledPrograms) -> None:
    with pytest.raises(ConflictError, match="directory 'parts' cannot be deleted"):
        await templates_ops.delete_template_dir("parts")

    assert _PART_B in installed.store.items


async def test_a_text_no_held_text_reaches_is_deleted(installed: InstalledPrograms) -> None:
    await storage_ops.delete_resource(_LOOSE)

    assert _LOOSE not in installed.store.items


def _hold_directly(monkeypatch: pytest.MonkeyPatch, template_id: str) -> ReferenceHolder:
    """Register a referee whose hook ``h``, the caller's own, names ``template_id``; answer its holder."""
    registered_records(monkeypatch, {"hooks": {"h": FixtureRecord(owner="admin")}})
    holder = holder_kinds.HOOK.holder(
        name="h",
        locator={"template": template_id, "site": "condition"},
        summary=f"hook 'h' names {template_id!r} at condition",
    )

    async def referee() -> dict[str, list[ReferenceHolder]]:
        return {template_id: [holder]}

    instance.app._template_delete_referee_registry.register(referee)
    return holder


async def test_a_text_a_held_text_names_by_a_literal_is_held_and_one_it_names_by_an_expression_is_not(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed.store.items.update(
        {
            "programs/mixed.jq": b'{% include "parts/literal.jq" %} and {% include ("parts/" ~ "computed.jq") %}',
            "parts/literal.jq": b"true",
            "parts/computed.jq": b"true",
        }
    )
    _hold_directly(monkeypatch, "programs/mixed.jq")

    with pytest.raises(ConflictError, match=r"hook 'h' names 'programs/mixed\.jq' at condition"):
        await templates_ops.delete_template("parts/literal.jq")
    await templates_ops.delete_template("parts/computed.jq")

    assert "parts/literal.jq" in installed.store.items
    assert "parts/computed.jq" not in installed.store.items


async def test_a_held_id_that_is_not_stored_is_not_found_and_reaches_nothing(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_directly(monkeypatch, "parts/gone.jq")

    with pytest.raises(RecordOutOfReachError, match=r"^file parts/gone\.jq is not yours or does not exist$"):
        await templates_ops.delete_template("parts/gone.jq")
    await storage_ops.delete_resource(_LOOSE)

    assert _LOOSE not in installed.store.items


async def test_a_blob_held_directly_is_refused_and_reaches_nothing(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_directly(monkeypatch, _BLOB)

    with pytest.raises(ConflictError, match=f"hook 'h' names '{_BLOB}' at condition"):
        await storage_ops.delete_resource(_BLOB)
    await storage_ops.delete_resource(_LOOSE)

    assert _BLOB in installed.store.items
    assert _LOOSE not in installed.store.items


def _hold_a_text_with_a_language_version(installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hook ``h`` names ``texts/greet``, whose Hebrew version alone includes ``texts/he-foot``."""
    installed.store.items.update(
        {
            "texts/greet": b"hello",
            "texts/greet@he": b'{% include "texts/he-foot" %}',
            "texts/he-foot": b"foot",
        }
    )
    _hold_directly(monkeypatch, "texts/greet")


async def test_a_text_only_a_language_version_of_a_held_text_includes_is_held_by_that_text_s_holders(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_a_text_with_a_language_version(installed, monkeypatch)

    with pytest.raises(ConflictError, match="hook 'h' names 'texts/greet' at condition") as caught:
        await templates_ops.delete_template("texts/he-foot")

    assert "file texts/he-foot cannot be deleted — held by:" in str(caught.value)
    assert "texts/he-foot" in installed.store.items


async def test_a_language_version_of_a_held_text_is_deleted_and_holds_nothing_after(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_a_text_with_a_language_version(installed, monkeypatch)

    await templates_ops.delete_template("texts/greet@he")
    await templates_ops.delete_template("texts/he-foot")

    assert "texts/greet@he" not in installed.store.items
    assert "texts/he-foot" not in installed.store.items


@pytest.mark.parametrize("paths", [["texts/he-foot", "texts/greet@he"], ["texts/greet@he", "texts/he-foot"]])
async def test_a_language_version_deleted_with_the_text_it_includes_does_not_hold_it(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch, paths: list[str]
) -> None:
    _hold_a_text_with_a_language_version(installed, monkeypatch)

    await instance.app.storage.resource_manager.refuse_held_objects(paths)


@pytest.mark.parametrize(
    "stored_id",
    [
        pytest.param("texts/greet@he/part", id="no-language"),
        pytest.param("texts/greet@HE", id="a-language-spelled-as-no-render-asks"),
        pytest.param("texts/greet@pt-br", id="a-region-spelled-as-no-render-asks"),
    ],
)
async def test_a_text_no_render_of_a_held_text_reads_in_its_place_holds_nothing(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch, stored_id: str
) -> None:
    _hold_a_text_with_a_language_version(installed, monkeypatch)
    installed.store.items[stored_id] = f'{{% include "{_LOOSE}" %}}'.encode()

    await templates_ops.delete_template(_LOOSE)

    assert _LOOSE not in installed.store.items


async def test_the_app_s_own_manager_refuses_a_text_only_a_language_version_includes(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_a_text_with_a_language_version(installed, monkeypatch)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)

    with pytest.raises(ConflictError, match="hook 'h' names 'texts/greet' at condition"):
        await templates_ops.delete_template("texts/he-foot")
