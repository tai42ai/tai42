"""A REAL Postgres and Redis exercise of an account's end over the conversation routes it owns.

It needs live backends: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres, and set ``TAI42_SKELETON_REAL_REDIS_URL``. Selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from tai42_contract.conversations import ApiConversationRoute
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control import principal_lifecycle
from tai42_skeleton.app import instance
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.operations.conversations import delete_conversation_route, route_registration
from tai42_skeleton.operations.conversations.threads_read import list_conversation_threads
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError

from .._env_gated_tiers import require_real_redis
from ..conversations.thread_delete_harness import seed_delivered_record
from ._acts_world import ActsWorld, acting_as, acts_world, lapse_ends

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


@pytest.fixture
async def routes(acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[BaseConversationsManager]:
    """The conversations manager over the live Redis, under a prefix of its own, the route kind registered."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", require_real_redis("the route's atomic delete"))
    monkeypatch.setenv("CONVERSATIONS_PREFIX", f"conversations-{uuid.uuid4().hex}")
    reset_all_settings()
    instance.app.ownership.register(route_registration())
    manager = get_conversations_manager()
    yield manager
    for name in (await manager.list_routes())[0]:
        await manager.delete_route(name)
    monkeypatch.undo()
    reset_all_settings()


def _route(name: str, owner: str) -> ApiConversationRoute:
    return ApiConversationRoute(
        route_name=name,
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="k-1",
        runs_as_fingerprint="fp",
        owner=owner,
    )


async def _put(routes: BaseConversationsManager, name: str, owner: str) -> str:
    """Store a route of ``owner``'s holding one thread; the thread's id."""
    await routes.put_route(_route(name, owner))
    thread = f"bridge:{name}:client-1"
    await seed_delivered_record(message_id=f"m-{name}", route_name=name, thread_id=thread)
    return thread


async def test_a_removal_that_deletes_removes_the_account_s_routes_with_their_thread_indexes(
    acts_world: ActsWorld, routes: BaseConversationsManager
) -> None:
    world = acts_world
    await _put(routes, "line-1", world.maker)
    await _put(routes, "line-2", world.maker)
    kept = await _put(routes, "line-a", world.admin)

    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, "delete")

    stored, unreadable = await routes.list_routes()
    assert (list(stored), unreadable) == (["line-a"], 0)
    assert [await routes.records.route_thread_ids(name) for name in ("line-1", "line-2", "line-a")] == [[], [], [kept]]
    assert world.told_to(world.admin) == [
        "Max's account was removed. Removed with the account: 2 routes (line-1, line-2)."
    ]


def _first_index_drop_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    drop = ConversationRecordStore.drop_route_threads
    lost: list[str] = []

    async def drop_after_one_loss(self: ConversationRecordStore, route_name: str) -> None:
        if not lost:
            lost.append(route_name)
            raise ConnectionError("the store dropped the connection")
        await drop(self, route_name)

    monkeypatch.setattr(ConversationRecordStore, "drop_route_threads", drop_after_one_loss)


async def test_a_removal_cut_between_a_route_s_row_and_its_thread_indexes_is_finished_by_its_rerun(
    acts_world: ActsWorld, routes: BaseConversationsManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    thread = await _put(routes, "line-1", world.maker)
    _first_index_drop_lost(monkeypatch)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError):
        await principal_lifecycle.delete_principal(world.maker, "delete")
    assert await routes.get_route("line-1") is None
    assert await routes.records.route_thread_ids("line-1") == [thread]

    await lapse_ends(world.maker)
    await complete_once()

    assert await routes.records.route_thread_ids("line-1") == []
    assert world.told_to(world.admin) == ["Max's account was removed. Removed with the account: 1 routes (line-1)."]
    await routes.put_route(_route("line-1", world.second_admin))
    with acting_as(world.second_admin):
        assert (await list_conversation_threads("line-1"))["total"] == 0


async def test_a_route_that_is_another_s_by_the_rerun_is_left(
    acts_world: ActsWorld, routes: BaseConversationsManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    await _put(routes, "line-1", world.maker)
    _first_index_drop_lost(monkeypatch)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError):
        await principal_lifecycle.delete_principal(world.maker, "delete")
    await routes.put_route(_route("line-1", world.second_admin))

    await lapse_ends(world.maker)
    await complete_once()

    stored = await routes.get_route("line-1")
    assert stored is not None
    assert stored.owner == world.second_admin
    with acting_as(world.second_admin):
        assert (await list_conversation_threads("line-1"))["total"] == 0


async def test_a_route_taking_the_name_of_one_whose_delete_was_cut_lists_none_of_its_threads(
    acts_world: ActsWorld, routes: BaseConversationsManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    await _put(routes, "line-1", world.maker)
    _first_index_drop_lost(monkeypatch)
    with acting_as(world.maker), pytest.raises(ConnectionError):
        await delete_conversation_route("line-1")

    await routes.put_route(_route("line-1", world.second_admin))

    with acting_as(world.second_admin):
        assert (await list_conversation_threads("line-1"))["total"] == 0
