"""The hook-runs listing's keyset walk: the outstanding section, then the failed one, each after a cursor."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_skeleton.hooks.runs.models import HOOK_RUNS_SECTIONS, HookRunsCursor, HookRunsSection
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

#: Reads up to ``count`` places of one section, ``(score, run id)``, in its order, past the given place.
SectionReader = Callable[[HookRunsSection, SortedSetPosition | None, int], Awaitable[list[SortedSetPosition]]]


def listed_sections(status: HookRunsSection | None) -> tuple[HookRunsSection, ...]:
    """The sections a listing of ``status`` walks, in order; ``None`` walks both."""
    return HOOK_RUNS_SECTIONS if status is None else (status,)


def section_descends(section: HookRunsSection) -> bool:
    """Whether ``section`` reads in descending order: the most recently failed run first."""
    return section == "failed"


async def walk_hook_runs(
    read_after: SectionReader, status: HookRunsSection | None, limit: int, after: HookRunsCursor | None
) -> tuple[list[str], HookRunsCursor | None]:
    """The ids of the page after ``after``, and the cursor of the next page (``None``: no run lies past it)."""
    sections = listed_sections(status)
    start = 0 if after is None else sections.index(after.section)
    collected: list[HookRunsCursor] = []
    for section in sections[start:]:
        place = after.position if after is not None and section == after.section else None
        read = await read_after(section, place, limit + 1 - len(collected))
        collected += [HookRunsCursor(section=section, position=position) for position in read]
        if len(collected) > limit:
            break
    page = collected[:limit]
    return [cursor.position.member for cursor in page], page[-1] if len(collected) > limit else None
