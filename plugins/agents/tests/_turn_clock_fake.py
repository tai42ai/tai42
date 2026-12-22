"""The turn's clock, as a platform wait calls it."""

from __future__ import annotations

from collections.abc import Hashable


class Clock:
    """The clock's two calls, recorded, each raising where the test says."""

    def __init__(self) -> None:
        self.told: list[tuple[Hashable, int | None]] = []
        self.stop_failure: Exception | None = None
        self.go_on_failure: Exception | None = None

    def wait_on_platform(self, wait: Hashable, *, turn: int) -> None:
        if self.stop_failure is not None:
            raise self.stop_failure
        self.told.append((wait, turn))

    def platform_answered(self, wait: Hashable) -> None:
        if self.go_on_failure is not None:
            raise self.go_on_failure
        self.told.append((wait, None))
