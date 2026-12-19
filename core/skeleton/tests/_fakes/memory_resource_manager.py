"""A real ``ResourceManager`` over an in-memory provider, every stored id usable."""

from __future__ import annotations

from tai42_skeleton.template import ResourceManager

from .memory_storage import InMemoryTextStorage
from .stored_use import EveryStoredIdUsable
from .template_holders import app_held_templates, app_held_through_store, app_write_referee


def resource_manager_holding(resources: dict[str, str]) -> ResourceManager:
    """A real resource manager whose provider serves ``resources`` (``{id: text}``) itself, uncopied."""
    return ResourceManager(
        InMemoryTextStorage.sharing(resources),
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_through_store=app_held_through_store,
        write_referee=app_write_referee,
        stored_uses=EveryStoredIdUsable,
    )
