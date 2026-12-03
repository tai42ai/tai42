"""A deployment-wide configuration names only a stored file shared with everyone, read from the files' records."""

from __future__ import annotations

from collections.abc import Collection, Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.tools import TemplateRef

from tai42_skeleton.app import instance
from tai42_skeleton.storage.everyone_shared import assert_all_shared_with_everyone, assert_shared_with_everyone
from tai42_skeleton.storage.ownership import StoredFileOwnership

from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    with tai42_app.bound(instance.build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/private", ".", owner="x")
        stage_stored_file(records, "x/named", ".", owner="x", visibility="shared", shared_with=["q"])
        stage_stored_file(records, "x/everyone", ".", owner="x", visibility="shared", shared_with="*")
        yield records


def _at(*ids: str) -> list[TemplateRef]:
    return [TemplateRef(id=resource_id, site="condition") for resource_id in ids]


async def test_a_file_shared_with_everyone_passes_whoever_writes(files: MemoryStoredFileOwnership) -> None:
    await assert_shared_with_everyone("role r", _at("x/everyone"), LookupError)


async def test_a_private_file_and_one_shared_with_named_principals_are_refused_with_one_line_each(
    files: MemoryStoredFileOwnership,
) -> None:
    with pytest.raises(LookupError) as caught:
        await assert_shared_with_everyone("principal p", _at("x/private", "x/everyone", "x/named"), LookupError)
    assert str(caught.value) == (
        "principal p names file x/private, which is not shared with everyone\n"
        "principal p names file x/named, which is not shared with everyone"
    )


async def test_a_file_the_records_lack_is_refused_with_the_existence_line(files: MemoryStoredFileOwnership) -> None:
    with pytest.raises(LookupError) as caught:
        await assert_shared_with_everyone("role r", _at("x/absent", "x/private"), LookupError)
    assert str(caught.value) == "stored id 'x/absent' at condition is not a stored template"


async def test_no_reference_reads_no_record(monkeypatch: pytest.MonkeyPatch) -> None:
    await assert_shared_with_everyone("role r", [], LookupError)


async def test_every_holder_of_one_write_is_named_in_one_refusal_in_input_order(
    files: MemoryStoredFileOwnership,
) -> None:
    holders = [("setting A", _at("x/private")), ("setting B", _at("x/everyone")), ("setting C", _at("x/named"))]
    with pytest.raises(LookupError) as caught:
        await assert_all_shared_with_everyone(holders, LookupError)
    assert str(caught.value) == (
        "setting A names file x/private, which is not shared with everyone\n"
        "setting C names file x/named, which is not shared with everyone"
    )


async def test_holders_naming_only_files_shared_with_everyone_pass(files: MemoryStoredFileOwnership) -> None:
    await assert_all_shared_with_everyone([("setting A", _at("x/everyone")), ("setting B", [])], LookupError)


async def test_with_access_control_off_files_not_shared_with_everyone_pass_unread(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    reads: list[list[str]] = []
    get_many = files.get_many

    async def _recorded(resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        reads.append(sorted(resource_ids))
        return await get_many(resource_ids)

    monkeypatch.setattr(files, "get_many", _recorded)
    await assert_all_shared_with_everyone([("setting A", _at("x/private")), ("role r", _at("x/named"))], LookupError)
    assert reads == []


async def test_with_access_control_off_a_file_the_records_lack_is_still_refused_with_the_existence_line(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    with pytest.raises(LookupError) as caught:
        await assert_shared_with_everyone("setting A", _at("x/absent", "x/private"), LookupError)
    assert str(caught.value) == "stored id 'x/absent' at condition is not a stored template"
