"""A disable of an app sleeps both its sandboxes; no other write of its ownership touches them."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.sandbox import SandboxError, SandboxSessionBeingCreatedError

from tai42_skeleton.publications.ownership import publication_registration
from tai42_skeleton.publications.store import publication_store

from ._owned_world import OwnedWorld, owned_world


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch, publications_pg: object, ledger_redis: object, open_reach: None
) -> Iterator[OwnedWorld]:
    with owned_world(monkeypatch) as made:
        yield made


async def _write_enabled(name: str, enabled: bool) -> None:
    registration = publication_registration()
    [(_, record)] = await registration.records_named([name])
    await registration.write_enabled(name, record, enabled)


async def _is_enabled(name: str) -> bool:
    return (await publication_store().get(name)).ownership.enabled


async def test_a_disable_sleeps_both_sandboxes_and_an_enable_starts_nothing(world: OwnedWorld) -> None:
    app = await world.made("tracker", "app")
    keys = [await world.brought_up(app), await world.brought_up(app, "test")]
    other = await world.brought_up(await world.made("board", "app"))

    await _write_enabled("tracker", False)
    slept = {**dict.fromkeys(keys, "asleep"), other: "running"}
    assert not await _is_enabled("tracker")
    assert await world.sandboxes() == slept
    assert world.sandbox.removed == []

    await _write_enabled("tracker", True)
    assert await _is_enabled("tracker")
    assert await world.sandboxes() == slept


async def test_a_wake_in_flight_is_no_error_of_the_disable(world: OwnedWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await world.made("tracker", "app")
    live, test = await world.brought_up(app), await world.brought_up(app, "test")
    sleep_session = world.sandbox.sleep_session
    waking = world.rows.rows[app.document_id, "live"].session

    async def refused_while_waking(session_id: str) -> None:
        if session_id == waking:
            raise SandboxSessionBeingCreatedError(live)
        await sleep_session(session_id)

    monkeypatch.setattr(world.sandbox, "sleep_session", refused_while_waking)
    await _write_enabled("tracker", False)

    assert not await _is_enabled("tracker")
    assert await world.sandboxes() == {live: "running", test: "asleep"}


async def test_a_sleep_that_fails_is_raised_with_the_app_disabled(
    world: OwnedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.brought_up(await world.made("tracker", "app"))

    async def failing(_session_id: str) -> None:
        raise SandboxError("the engine is down")

    monkeypatch.setattr(world.sandbox, "sleep_session", failing)
    with pytest.raises(SandboxError, match="the engine is down"):
        await _write_enabled("tracker", False)
    assert not await _is_enabled("tracker")


async def test_a_disable_of_files_asks_no_sandbox(world: OwnedWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.made("docs")

    async def asked() -> None:
        raise AssertionError("a files publication has no sandbox")

    monkeypatch.setattr(world.sandbox, "list_sessions", asked)
    await _write_enabled("docs", False)
    assert not await _is_enabled("docs")
