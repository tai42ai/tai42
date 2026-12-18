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

from .._fakes.stored_file_ownership import install_stored_file_ownership, records_of
from .._fakes.stored_programs import InstalledPrograms, install_stored_programs

pytestmark = pytest.mark.usefixtures("admin_caller")

_TOP = "programs/top.jq"
_PART_A = "parts/a.jq"
_PART_B = "parts/b.jq"
_HELD_CHAIN = {_TOP, _PART_A, _PART_B}
_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}
_BLOBS = 1000


class _Calls:
    """The provider reads one test makes: each ``list`` directory and each loaded path."""

    def __init__(self) -> None:
        self.listed: list[str | None] = []
        self.loaded: list[str] = []

    def clear(self) -> None:
        self.listed.clear()
        self.loaded.clear()


def _counted(programs: InstalledPrograms, calls: _Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    """Record every ``list`` and ``load_bytes`` the provider serves into ``calls``."""
    store = programs.store
    listed, loaded = store.list, store.load_bytes

    async def list_(directory: str | None = None) -> list[str]:
        calls.listed.append(directory)
        return await listed(directory)

    async def load_bytes(path: str) -> bytes:
        calls.loaded.append(path)
        return await loaded(path)

    monkeypatch.setattr(store, "list", list_)
    monkeypatch.setattr(store, "load_bytes", load_bytes)


@pytest.fixture
async def installed(monkeypatch: pytest.MonkeyPatch) -> tuple[InstalledPrograms, _Calls]:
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
    calls = _Calls()
    _counted(programs, calls, monkeypatch)
    return programs, calls


async def test_an_object_delete_lists_only_the_library_place_and_reads_only_the_held_chain(
    installed: tuple[InstalledPrograms, _Calls],
) -> None:
    programs, calls = installed

    await storage_ops.delete_resource("parts/loose.jq")

    assert calls.listed == [LIBRARY_DIR_ID]
    assert set(calls.loaded) <= _HELD_CHAIN
    assert "parts/loose.jq" not in programs.store.items


async def test_a_delete_after_the_held_chain_is_compiled_reads_nothing(
    installed: tuple[InstalledPrograms, _Calls],
) -> None:
    programs, calls = installed
    await storage_ops.delete_resource("parts/loose.jq")
    calls.clear()

    await storage_ops.delete_resource("parts/other.jq")

    assert (calls.listed, calls.loaded) == ([], [])
    assert "parts/other.jq" not in programs.store.items


async def test_a_refused_delete_of_an_included_text_lists_only_the_library_place_and_reads_only_the_held_chain(
    installed: tuple[InstalledPrograms, _Calls],
) -> None:
    programs, calls = installed

    with pytest.raises(ConflictError, match=f"file {_PART_B} cannot be deleted"):
        await templates_ops.delete_template(_PART_B)

    assert calls.listed == [LIBRARY_DIR_ID]
    assert set(calls.loaded) <= _HELD_CHAIN
    assert _PART_B in programs.store.items


async def test_a_blob_delete_lists_only_the_library_place_and_reads_no_blob(
    installed: tuple[InstalledPrograms, _Calls],
) -> None:
    programs, calls = installed

    await storage_ops.delete_resource("media/blob00000.bin")

    assert calls.listed == [LIBRARY_DIR_ID]
    assert set(calls.loaded) <= _HELD_CHAIN
    assert "media/blob00000.bin" not in programs.store.items


async def test_a_directory_delete_lists_only_the_library_place(installed: tuple[InstalledPrograms, _Calls]) -> None:
    programs, calls = installed

    with pytest.raises(ConflictError, match="directory 'parts' cannot be deleted"):
        await templates_ops.delete_template_dir("parts")

    assert calls.listed == [LIBRARY_DIR_ID]
    assert set(calls.loaded) <= _HELD_CHAIN
    assert _PART_B in programs.store.items
