"""The run of an interval act — the reap, the retention, the recovery — over its items, each act made named by its text.

The run returns the texts and logs none; its caller logs them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from tai42_contract.sandbox import SandboxActsFailedError


async def act_on_each[T](
    items: Iterable[T],
    act: Callable[[T, list[str]], Awaitable[None]],
    *,
    label: Callable[[T], str],
    what: str,
) -> list[str]:
    """Run ``act`` on every item, each appending the texts of the acts it made; return the texts.

    A failed item's error is noted with its ``label``; after the last item the failures are raised
    as one :class:`SandboxActsFailedError`, whose text names their count and the first with its
    label, each act made, before or after a failure, riding it as a note.
    """
    acts: list[str] = []
    errors: list[Exception] = []
    first: str | None = None
    for item in items:
        try:
            await act(item, acts)
        except Exception as error:
            failed = label(item)
            error.add_note(f"the act that failed: {failed}")
            errors.append(error)
            first = first or f"{failed}: {error!r}"
    if errors:
        group = SandboxActsFailedError(f"{what}: {len(errors)} act(s) failed; the first, {first}", errors)
        _note_acts(group, acts)
        raise group
    return acts


def _note_acts(error: BaseException, acts: list[str]) -> None:
    for made in acts:
        error.add_note(f"made: {made}")
