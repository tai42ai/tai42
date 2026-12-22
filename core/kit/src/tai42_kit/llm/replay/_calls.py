"""One model call under a replay mode: answered by its recording, or made live and recorded."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Literal

from tai42_kit.llm.replay._errors import ModelCallNotRecordedError
from tai42_kit.llm.replay._key import key_of
from tai42_kit.llm.replay._store import ReplayStore
from tai42_kit.model_replay_settings import model_replay_settings

logger = logging.getLogger(__name__)

ActiveMode = Literal["record", "replay"]


@dataclass(frozen=True)
class ReplayCall:
    """A call that may proceed: ``recorded`` is its response, or ``None`` when it is to be made live."""

    key: str
    recorded: Any | None
    _projection: Mapping[str, Any]
    _store: ReplayStore

    def record(self, response: Any) -> Any:
        """Record the live ``response`` and return the one to answer with.

        That is another process's when it recorded the same call first: a conversation must carry the
        recorded answer forward, or its later turns are recorded under inputs no replay produces.
        """
        return self._store.publish(self.key, self._projection, response)


class ReplayCalls:
    """Opens each call of a model against the recordings."""

    def __init__(self, mode: ActiveMode, store: ReplayStore) -> None:
        """Answer from ``store``; ``mode`` decides what a call it does not hold does."""
        self._mode = mode
        self._store = store

    def open(self, projection: Mapping[str, Any]) -> ReplayCall:
        """Look the call up; in ``replay`` mode one with no recording raises :class:`ModelCallNotRecordedError`."""
        key = key_of(projection)
        recorded = self._store.read(projection["kind"], key)
        if recorded is None and self._mode == "replay":
            self._refuse(key, projection)
        return ReplayCall(key, recorded, projection, self._store)

    def _refuse(self, key: str, projection: Mapping[str, Any]) -> None:
        failure: OSError | None = None
        try:
            request = f"the request is written to {self._store.write_miss(key, projection)}"
        except OSError as exc:
            failure = exc
            request = f"the request could not be written ({exc})"
        error = ModelCallNotRecordedError(
            f"no recording for this call: kind {projection['kind']}, model {projection['model']!r}, key {key}; "
            f"{request}; MODEL_REPLAY_MODE=replay makes no live call (use record to collect it)"
        )
        logger.error("%s", error)
        raise error from failure


def active_replay() -> ReplayCalls | None:
    """The process's replay, or ``None`` when ``MODEL_REPLAY_MODE`` is ``off``."""
    settings = model_replay_settings()
    if settings.mode == "off" or settings.dir is None:
        return None
    if settings.mode == "replay" and not settings.dir.is_dir():
        raise ValueError(
            f"MODEL_REPLAY_DIR {str(settings.dir)!r} is not a directory; MODEL_REPLAY_MODE=replay reads it"
        )
    return _replay_calls(settings.mode, settings.dir)


@cache
def _replay_calls(mode: ActiveMode, directory: Path) -> ReplayCalls:
    return ReplayCalls(mode, ReplayStore(directory))
