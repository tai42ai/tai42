"""Settings read with chosen environment variables unset, for tests of an unconfigured process."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from tai42_kit.settings.cache_registry import reset_all_settings

__all__ = ["settings_env_cleared"]


@contextmanager
def settings_env_cleared(names: Iterable[str]) -> Iterator[None]:
    """Unset each variable of ``names`` for the block, with every settings cache reset before and after it.

    The variables set on entry are set again on exit.
    """
    kept = {name: os.environ.pop(name) for name in names if name in os.environ}
    reset_all_settings()
    try:
        yield
    finally:
        os.environ.update(kept)
        reset_all_settings()
