"""The run of an interval act — the reap, the retention, the walk — over its items, each act it made named by its text.

The act returns the texts and logs none; its caller logs them. One item's failure never keeps the
act from the items after it: every item is tried, then the failures are raised together as one
:class:`~tai42_contract.sandbox.SandboxActsFailedError`, the texts of the acts made carried on the
error, so the caller that logs the error logs them too.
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
    as one :class:`SandboxActsFailedError`, each act already made riding it as a note.
    """
    acts: list[str] = []
    errors: list[Exception] = []
    for item in items:
        try:
            await act(item, acts)
        except Exception as error:
            error.add_note(f"the act that failed: {label(item)}")
            errors.append(error)
    if errors:
        group = SandboxActsFailedError(f"{what}: {len(errors)} act(s) failed", errors)
        _note_acts(group, acts)
        raise group
    return acts


def _note_acts(error: BaseException, acts: list[str]) -> None:
    for made in acts:
        error.add_note(f"made before the failure: {made}")
