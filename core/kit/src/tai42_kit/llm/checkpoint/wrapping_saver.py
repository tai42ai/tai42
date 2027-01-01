"""The saver around a saver: what every layer of the kit's savers takes from the saver it wraps."""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver


class WrappingSaver(BaseCheckpointSaver):
    """A saver around ``inner``, whose serializer, configuration fields and channel versions it has."""

    def __init__(self, inner: BaseCheckpointSaver) -> None:
        """Wrap ``inner``, which carries its final serializer."""
        self.inner = inner
        self.serde = inner.serde

    @property
    def config_specs(self) -> list:
        """The inner saver's configuration fields."""
        return self.inner.config_specs

    def get_next_version(self, current: Any, channel: None) -> Any:
        """The inner saver's next channel version."""
        return self.inner.get_next_version(current, channel)
