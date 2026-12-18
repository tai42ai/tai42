"""A real ``ResourceManager`` over an in-memory provider, every stored id usable."""

from __future__ import annotations

from collections.abc import MutableMapping

from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager

from .recording_storage import MappedStorage
from .stored_use import EveryStoredIdUsable
from .template_holders import app_held_templates, app_held_through_store, app_write_referee


def resource_manager_holding(resources: MutableMapping[str, str]) -> ResourceManager:
    """A real resource manager whose provider serves ``resources`` (``{id: text}``)."""

    class _Store(MappedStorage):
        def __init__(self) -> None:
            super().__init__(resources)

    registry = StorageRegistry()
    registry.register_storage(_Store)
    return ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_through_store=app_held_through_store,
        write_referee=app_write_referee,
        stored_uses=EveryStoredIdUsable,
    )
