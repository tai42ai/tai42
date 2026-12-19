"""Independent acts each tried whatever the others' outcome, the first failure raised with the rest noted on it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable


async def attempt_each(attempts: Iterable[Callable[[], Awaitable[object]]]) -> None:
    """Await each of ``attempts`` in order whatever the others' outcome; the first failure raises, the rest noted on it.

    The first failure keeps its own type, so a caller reads it as it would read that act alone.
    One failure object several acts raise counts once. A cancellation is no failure: it ends the run at once.
    """
    failures: list[Exception] = []
    for attempt in attempts:
        try:
            await attempt()
        except Exception as failed:
            if not any(failed is seen for seen in failures):
                failures.append(failed)
    if failures:
        first, *others = failures
        for other in others:
            first.add_note(f"also failed: {other!r}")
        raise first
