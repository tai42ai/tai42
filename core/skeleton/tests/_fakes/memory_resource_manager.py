"""A real ``ResourceManager`` over an in-memory provider, every stored id usable."""

from __future__ import annotations

from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.template import ResourceManager

from .memory_storage import InMemoryTextStorage
from .served_references import no_media_of_this_deployment, unread_served_media
from .stored_use import EveryStoredIdUsable
from .template_holders import app_held_templates


def resource_manager_holding(resources: dict[str, str]) -> ResourceManager:
    """A real resource manager whose provider serves ``resources`` (``{id: text}``) itself, uncopied."""
    return ResourceManager(
        InMemoryTextStorage.sharing(resources),
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
