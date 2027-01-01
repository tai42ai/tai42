"""The stored-id reference check: a write names a stored file as its writer's use; a restore asks the records.

The writer's check is the one use check as the acting principal, so another maker's private file and an
absent key get one answer; a file in reach (owned, or shared) passes; a disabled one is refused with the
kind's text. The restore's check asks only whether the records hold the key.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.tools import TemplateRef
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import instance
from tai42_skeleton.app.build import build_app
from tai42_skeleton.storage import references as references_module
from tai42_skeleton.storage.references import (
    assert_templates_recorded,
    assert_templates_usable,
    template_reference_faults,
)
from tai42_skeleton.template.errors import NoStorageProviderError

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    with tai42_app.bound(build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/private", ".", owner="x")
        stage_stored_file(records, "x/shared", ".", owner="x", visibility="shared", shared_with=["q"])
        stage_stored_file(records, "q/own", ".", owner="q")
        stage_stored_file(records, "q/off", ".", owner="q", enabled=False)
        yield records


def _at(*ids: str) -> list[TemplateRef]:
    return [TemplateRef(id=resource_id, site="condition") for resource_id in ids]


async def test_a_reference_to_another_maker_s_private_file_answers_the_absent_file_s_line(
    files: MemoryStoredFileOwnership,
) -> None:
    with bound_caller_identity("q"):
        assert await template_reference_faults(_at("x/private", "x/absent")) == [
            "stored id 'x/private' at condition is not a stored template",
            "stored id 'x/absent' at condition is not a stored template",
        ]


async def test_a_reference_to_an_owned_or_a_shared_file_passes(files: MemoryStoredFileOwnership) -> None:
    with bound_caller_identity("q"):
        await assert_templates_usable(_at("q/own", "x/shared"), LookupError)


async def test_a_reference_to_a_disabled_file_is_refused_with_the_kind_s_text(files: MemoryStoredFileOwnership) -> None:
    with bound_caller_identity("q"):
        assert await template_reference_faults(_at("q/off")) == [
            "stored id 'q/off' at condition: file q/off is disabled"
        ]


async def test_a_reference_with_no_acting_principal_reaches_no_file(files: MemoryStoredFileOwnership) -> None:
    assert await template_reference_faults(_at("q/own")) == ["stored id 'q/own' at condition is not a stored template"]


async def test_a_restore_naming_another_maker_s_private_file_passes_and_an_absent_one_is_refused(
    files: MemoryStoredFileOwnership,
) -> None:
    with bound_caller_identity("q"):
        await assert_templates_recorded(_at("x/private", "q/off"), LookupError)
        with pytest.raises(LookupError) as caught:
            await assert_templates_recorded(_at("x/private", "x/absent"), LookupError)
    assert str(caught.value) == "stored id 'x/absent' at condition is not a stored template"


@pytest.mark.parametrize("check", ["use", "record"])
async def test_with_no_storage_provider_a_reference_to_a_recorded_file_answers_the_provider_501(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    asserted = assert_templates_usable if check == "use" else assert_templates_recorded
    with bound_caller_identity("q"), pytest.raises(NoStorageProviderError):
        await asserted(_at("q/own"), LookupError)


async def test_a_non_canonical_id_answers_the_guard_line_without_asking_the_records(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _never(resource_id: str) -> None:
        raise AssertionError(f"asked the records for {resource_id!r}")

    monkeypatch.setattr(references_module, "check_stored_file_use", _never)
    assert await template_reference_faults([TemplateRef(id="./x", site="output_schema")]) == [
        "stored id './x' at output_schema: non-canonical store key './x': "
        "a key is '/'-separated names with no empty, '.' or '..' segment"
    ]


async def test_one_id_at_two_sites_is_two_lines_and_one_ask(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    async def _absent(resource_id: str) -> None:
        asked.append(resource_id)
        raise FileNotFoundError(resource_id)

    monkeypatch.setattr(references_module, "check_stored_file_use", _absent)
    refs = [
        TemplateRef(id="jq/missing", site="states[0].subject_expr"),
        TemplateRef(id="jq/missing", site="states[0].scope_expr"),
        TemplateRef(id="jq/missing", site="states[0].subject_expr"),
    ]
    assert await template_reference_faults(refs) == [
        "stored id 'jq/missing' at states[0].subject_expr is not a stored template",
        "stored id 'jq/missing' at states[0].scope_expr is not a stored template",
    ]
    assert asked == ["jq/missing"]


async def test_the_distinct_ids_are_checked_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"jq/t{i}" for i in range(5)]
    in_flight: set[str] = set()
    all_in_flight = asyncio.Event()

    async def _check(resource_id: str) -> None:
        in_flight.add(resource_id)
        if in_flight == set(ids):
            all_in_flight.set()
        await asyncio.wait_for(all_in_flight.wait(), timeout=WAIT_TIMEOUT_S)
        raise FileNotFoundError(resource_id)

    monkeypatch.setattr(references_module, "check_stored_file_use", _check)
    refs = [TemplateRef(id=resource_id, site="system_prompt") for resource_id in [*ids, ids[0]]]
    assert await template_reference_faults(refs) == [
        f"stored id {resource_id!r} at system_prompt is not a stored template" for resource_id in ids
    ]


async def test_a_store_failure_cancels_the_checks_still_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = OSError("store unreachable")
    cancelled: list[str] = []

    async def _check(resource_id: str) -> None:
        if resource_id == "jq/fails":
            raise failure
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(resource_id)
            raise

    monkeypatch.setattr(references_module, "check_stored_file_use", _check)
    refs = [TemplateRef(id=resource_id, site="system_prompt") for resource_id in ("jq/slow", "jq/fails")]
    with pytest.raises(OSError, match=r"^store unreachable$") as caught:
        await asyncio.wait_for(template_reference_faults(refs), timeout=WAIT_TIMEOUT_S)
    assert caught.value is failure
    assert cancelled == ["jq/slow"]


async def test_failures_that_land_together_propagate_as_their_group(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _check(resource_id: str) -> None:
        raise OSError(f"{resource_id} unreachable")

    monkeypatch.setattr(references_module, "check_stored_file_use", _check)
    refs = [TemplateRef(id=resource_id, site="system_prompt") for resource_id in ("jq/a", "jq/b")]
    with pytest.raises(ExceptionGroup) as caught:
        await template_reference_faults(refs)
    assert sorted(str(error) for error in caught.value.exceptions) == ["jq/a unreachable", "jq/b unreachable"]
