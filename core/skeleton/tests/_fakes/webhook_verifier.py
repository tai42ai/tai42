"""A webhook verifier a test controls: it records each ``verify`` call and can raise."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from tai42_contract.webhooks import FreshnessWindow, ReplayDefense

ReplayAnswer = Callable[[bytes, Mapping[str, str], dict[str, Any]], ReplayDefense]


class RecordingVerifier:
    """A controllable verifier: records each ``verify`` call, optionally raises,
    and declares its ``post_only`` delivery constraint. Its replay defense defaults
    to a :class:`FreshnessWindow` (no seen-set); a test wanting the dedup path passes
    ``replay=`` a :class:`ReplayDefense` (or a callable ``(body, headers, config)``
    that returns one / raises)."""

    def __init__(
        self,
        *,
        post_only: bool = False,
        raise_exc: Exception | None = None,
        order: list | None = None,
        replay: ReplayDefense | ReplayAnswer | None = None,
    ) -> None:
        self.post_only = post_only
        self._raise = raise_exc
        self._order = order
        self._replay: ReplayDefense | ReplayAnswer = replay if replay is not None else FreshnessWindow()
        self.calls: list = []

    async def verify(self, body: bytes, headers: Mapping[str, str], config: dict[str, Any]) -> None:
        if self._order is not None:
            self._order.append("verify")
        self.calls.append((body, dict(headers), config))
        if self._raise is not None:
            raise self._raise

    def replay_defense(self, body: bytes, headers: Mapping[str, str], config: dict[str, Any]) -> ReplayDefense:
        if self._order is not None:
            self._order.append("replay_defense")
        if isinstance(self._replay, ReplayDefense):
            return self._replay
        return self._replay(body, headers, config)
