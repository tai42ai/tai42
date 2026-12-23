"""Which questions a waiting run is open on are its caller's to answer, read as the store has them now."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.park_drivers import ParkDriver, owner_of
from tai42_kit.interactions.park_nesting import nesting_of_key
from tai42_kit.interactions.park_waited import OpenQuestions, open_questions_behind

from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import InteractionStore

__all__ = ["caller_questions", "questions_behind_answer"]


async def caller_questions(interaction_ids: Sequence[str]) -> list[str]:
    """Those of ``interaction_ids`` that are open and asked of the caller, in the order given.

    None where the interactions store is unconfigured.
    """
    if not interaction_ids or not interactions_store_configured():
        return []
    settings = interactions_settings()
    async with client_ctx(RedisClient, settings.redis) as r:
        return await InteractionStore(settings.key_prefix).open_caller_questions(r, interaction_ids)


async def questions_behind_answer(answered: str) -> OpenQuestions | None:
    """The questions still open behind the step that waits once the question ``answered`` was answered.

    That step is the one that asked it, else, once that one ended, the outermost of the runs it is nested in that still
    waits; with none waiting there are no questions. ``None`` where no driver's index holds ``answered``.
    """
    asked = await owner_of(answered)
    if asked is None:
        return None
    behind = await _questions_behind(asked)
    if behind is not None:
        return behind
    for chain_key in await nesting_of_key(answered):
        waiting = await owner_of(chain_key)
        behind = None if waiting is None else await _questions_behind(waiting)
        if behind is not None:
            return behind
    return OpenQuestions((), None, {}, ())


async def _questions_behind(owned: tuple[ParkDriver, dict[str, Any]]) -> OpenQuestions | None:
    """The questions open behind the live step ``owned`` holds, ``None`` where that step ended."""
    driver, entry = owned
    if driver.index.tombstone_kind(entry) != "live":
        return None
    return await open_questions_behind(driver.index, *driver.index.entry_coordinates(entry))
