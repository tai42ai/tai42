"""A delete reads only the texts its holders hold and what those include, whatever else the store holds.

The store holds a held chain of included texts, a loose text and many binary objects no holder
names. A delete reads the holders' records, the held texts and what they include, and the jq library's
place, listed once while its texts are not held. It reads no object outside that and never lists the
store or a directory, so the counts do not grow with the number of unrelated objects.
"""

from __future__ import annotations

import pytest

import tai42_skeleton.operations.storage as storage_ops
import tai42_skeleton.operations.templates as templates_ops
from tai42_skeleton.jq_library import LIBRARY_DIR_ID
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import state_templates as state_templates_ops

from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import install_stored_file_ownership, records_of
from .._fakes.stored_programs import InstalledPrograms, install_stored_programs

pytestmark = pytest.mark.usefixtures("admin_caller")

_TOP = "programs/top.jq"
_PART_A = "parts/a.jq"
_PART_B = "parts/b.jq"
_HELD_CHAIN = {_TOP, _PART_A, _PART_B}
_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}
_BLOBS = 1000


def _listed(store: InMemoryBytesStorage) -> list[str | None]:
    return [call[1] for call in store.calls if call[0] == "list"]


def _read(store: InMemoryBytesStorage) -> set[str]:
    return {call[1] for call in store.calls if call[0] != "list"}


@pytest.fixture
async def installed(monkeypatch: pytest.MonkeyPatch) -> InstalledPrograms:
    """State template ``t`` reads ``_TOP``, which includes ``_PART_A``, which includes ``_PART_B``; blobs beside."""
    programs = install_stored_programs(
        monkeypatch,
        {
            _TOP: f'{{% include "{_PART_A}" %}}',
            _PART_A: f'{{% include "{_PART_B}" %}}',
            _PART_B: "(.ledger // []) | length > 0",
            "parts/loose.jq": "true",
            "parts/other.jq": "true",
        },
    )
    for index in range(_BLOBS):
        programs.store.items[f"media/blob{index:05d}.bin"] = b"\xff\xfe" + bytes([index % 256])
    # The stored files' records live beside the provider, as the records store keeps them: no provider read.
    install_stored_file_ownership(monkeypatch, records_of(programs.store.items))
    await state_templates_ops.put_state_template(
        "t", {"schema": _SCHEMA, "template_jq": {"top": {"purpose": "input", "jq": {"id": _TOP}}}}
    )
    programs.store.calls.clear()
    return programs


async def test_an_object_delete_lists_only_the_library_place_and_reads_only_the_held_chain(
    installed: InstalledPrograms,
) -> None:
    programs = installed

    await storage_ops.delete_resource("parts/loose.jq")

    assert _listed(programs.store) == [LIBRARY_DIR_ID]
    assert _read(programs.store) <= _HELD_CHAIN
    assert "parts/loose.jq" not in programs.store.items


async def test_a_delete_after_the_held_chain_is_compiled_reads_nothing(
    installed: InstalledPrograms,
) -> None:
    programs = installed
    await storage_ops.delete_resource("parts/loose.jq")
    programs.store.calls.clear()

    await storage_ops.delete_resource("parts/other.jq")

    assert programs.store.calls == []
    assert "parts/other.jq" not in programs.store.items


async def test_a_refused_delete_of_an_included_text_lists_only_the_library_place_and_reads_only_the_held_chain(
    installed: InstalledPrograms,
) -> None:
    programs = installed

    with pytest.raises(ConflictError, match=f"file {_PART_B} cannot be deleted"):
        await templates_ops.delete_template(_PART_B)

    assert _listed(programs.store) == [LIBRARY_DIR_ID]
    assert _read(programs.store) <= _HELD_CHAIN
    assert _PART_B in programs.store.items


async def test_a_blob_delete_lists_only_the_library_place_and_reads_no_blob(
    installed: InstalledPrograms,
) -> None:
    programs = installed

    await storage_ops.delete_resource("media/blob00000.bin")

    assert _listed(programs.store) == [LIBRARY_DIR_ID]
    assert _read(programs.store) <= _HELD_CHAIN
    assert "media/blob00000.bin" not in programs.store.items


async def test_a_directory_delete_lists_only_the_library_place(installed: InstalledPrograms) -> None:
    programs = installed

    with pytest.raises(ConflictError, match="directory 'parts' cannot be deleted"):
        await templates_ops.delete_template_dir("parts")

    assert _listed(programs.store) == [LIBRARY_DIR_ID]
    assert _read(programs.store) <= _HELD_CHAIN
    assert _PART_B in programs.store.items
