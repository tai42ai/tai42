"""The backend's schedule store per generation, and the read of every schedule it holds."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_kit.backend import stored_schedules
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.stored_schedules import (
    register_schedule_store,
    schedule_store,
    schedule_store_registered,
    stored_schedule_records,
)
from tai42_kit.backend.testing import schedule_store_on
from tai42_kit.utils.schedule_subject import SCHEDULE_TARGET_KIND_ARG

from .surface_fakes import OWNERSHIP, TOOL_ARG, FakeStore, surface_settings


@pytest.fixture
def no_store() -> Iterator[None]:
    with stored_schedules.registrations_fresh():
        yield


@pytest.fixture
def store() -> Iterator[FakeStore]:
    registered = FakeStore()
    with schedule_store_on(registered, surface_settings):
        yield registered


@pytest.mark.usefixtures("no_store")
async def test_a_generation_no_backend_registered_a_store_in_has_none_to_read() -> None:
    assert not schedule_store_registered()
    with pytest.raises(RuntimeError, match="no scheduling backend registered a schedule store"):
        schedule_store()
    with pytest.raises(RuntimeError, match="no scheduling backend registered a schedule store"):
        await stored_schedule_records()


@pytest.mark.usefixtures("no_store")
async def test_the_registered_store_is_the_one_read() -> None:
    store = FakeStore()
    register_schedule_store(store, surface_settings)
    assert schedule_store_registered()
    assert schedule_store() is store
    assert await stored_schedule_records() == []


async def test_the_records_are_ordered_by_name_whatever_order_the_store_answers_in(store: FakeStore) -> None:
    for name in ("c", "a", "b"):
        store.seed(name, paused=name == "a")
    assert [(record.name, record.paused) for record in await stored_schedule_records()] == [
        ("a", True),
        ("b", False),
        ("c", False),
    ]


async def test_a_record_is_the_schedule_s_definition_with_its_target_out_of_its_kwargs(store: FakeStore) -> None:
    store.seed("s1", text="hi")
    (record,) = await stored_schedule_records()
    assert (record.target_kind, record.target_name) == ("tool", "sample_tool")
    assert (record.args, record.kwargs) == ([1], {"text": "hi"})
    assert record.cadence == store.schedules["s1"].cadence
    assert record.ownership == OWNERSHIP


async def test_the_target_is_read_under_the_argument_the_backend_s_settings_name() -> None:
    store = FakeStore()
    store.seed("s1")
    kwargs = store.schedules["s1"].kwargs
    kwargs["fired_tool"] = kwargs.pop(TOOL_ARG)
    with schedule_store_on(store, lambda: BackendDispatchSettings(tool_name_arg="fired_tool")):
        (record,) = await stored_schedule_records()
    assert (record.target_name, record.kwargs) == ("sample_tool", {})


@pytest.mark.parametrize("left_out", [TOOL_ARG, SCHEDULE_TARGET_KIND_ARG])
async def test_a_stored_schedule_without_its_target_raises(store: FakeStore, left_out: str) -> None:
    store.seed("s1")
    del store.schedules["s1"].kwargs[left_out]
    with pytest.raises(ValueError, match="it was not created through this backend's schedule door"):
        await stored_schedule_records()


def test_a_store_put_on_for_a_block_gives_way_to_the_one_before_it(store: FakeStore) -> None:
    other = FakeStore()
    with schedule_store_on(other, surface_settings):
        assert schedule_store() is other
    assert schedule_store() is store


def test_a_store_registered_while_staging_is_read_once_committed(store: FakeStore) -> None:
    staged = FakeStore()
    stored_schedules.begin_staging()
    register_schedule_store(staged, surface_settings)
    assert schedule_store() is store
    stored_schedules.commit_staging()
    assert schedule_store() is staged


@pytest.mark.usefixtures("store")
def test_a_generation_built_with_no_store_holds_none_once_committed() -> None:
    stored_schedules.begin_staging()
    assert schedule_store_registered()
    stored_schedules.commit_staging()
    assert not schedule_store_registered()


def test_a_failed_build_keeps_the_committed_store(store: FakeStore) -> None:
    stored_schedules.begin_staging()
    register_schedule_store(FakeStore(), surface_settings)
    stored_schedules.abort_staging()
    assert schedule_store() is store


def test_a_reset_clears_the_generation_under_construction_alone(store: FakeStore) -> None:
    stored_schedules.begin_staging()
    register_schedule_store(FakeStore(), surface_settings)
    stored_schedules.reset_registry()
    assert schedule_store() is store
    stored_schedules.commit_staging()
    assert not schedule_store_registered()


def test_a_store_registered_in_a_kept_block_gives_way_to_the_one_before_it(store: FakeStore) -> None:
    other = FakeStore()
    with stored_schedules.registrations_kept():
        assert schedule_store() is store
        register_schedule_store(other, surface_settings)
        assert schedule_store() is other
    assert schedule_store() is store
