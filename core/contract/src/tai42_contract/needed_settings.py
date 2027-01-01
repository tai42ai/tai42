"""The settings an implementation needs: the env vars without which no call can reach it."""

from __future__ import annotations

from abc import ABC


class NeedsSettings(ABC):  # noqa: B024 every method has a default an implementation may keep
    """An implementation that may need settings of the deployment before a call can reach it."""

    def missing_settings(self) -> tuple[str, ...]:
        """The env vars this implementation needs set before a call can reach it, by name, that are not set.

        ``()`` when every one is set, and always for one that needs none; read at each call, so a setting
        a reload applies is seen. An implementation that refuses a call without a setting names it here.
        """
        return ()
