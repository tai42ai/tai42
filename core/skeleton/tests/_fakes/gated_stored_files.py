"""The app's content store over an in-memory bytes provider, its stored files' records in memory, access control on.

A render by id meets the real use check (``StoredFileUses``) over the records a test
stages, as the acting principal bound at the render.
"""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.storage.stored_files import StoredFileUses
from tai42_skeleton.template import ResourceManager

from .bus import FakeBus
from .live_principals import every_owner_live
from .memory_storage import InMemoryBytesStorage
from .ownership_check import set_ownership_gate
from .served_references import no_media_of_this_deployment, unread_served_media
from .stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .template_holders import app_held_templates


def stage_content_store(monkeypatch: pytest.MonkeyPatch) -> InMemoryBytesStorage:
    """Install the content store and the real use check on the app, access control on; answer the store's provider.

    The records' store and the owners' standing are the caller's to stage.
    """
    provider = InMemoryBytesStorage()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    monkeypatch.setattr(
        instance.app,
        "_resource_manager_cache",
        ResourceManager(
            provider,
            on_evicted=instance.app._fire_template_evicted,
            held_templates=app_held_templates,
            held_alone=agent_holders_of,
            stored_uses=StoredFileUses,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
            stored_ids_starting_with=stored_ids_starting_with,
        ),
    )
    monkeypatch.setattr(instance.app, "_bus", FakeBus())

    async def _readable(tags: Any) -> frozenset[str]:
        return frozenset(tags)

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(check_module, "readable_feature_tags", _readable)
    monkeypatch.setattr(check_module, "principal_readable_feature_tags", lambda _principal, tags: _readable(tags))
    return provider


def stage_gated_stored_files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """The content store of :func:`stage_content_store`, every owner live; answer the records."""
    stage_content_store(monkeypatch)
    every_owner_live(monkeypatch)
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


def stage_stored_file(
    records: MemoryStoredFileOwnership, resource_id: str, text: str, *, owner: str, **fields: Any
) -> None:
    """Stage ``resource_id`` holding ``text`` as ``owner``'s stored file, with ``fields`` over the created defaults."""
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    provider.put(resource_id, text.encode("utf-8"))
    records.own(resource_id, owner, **fields)
