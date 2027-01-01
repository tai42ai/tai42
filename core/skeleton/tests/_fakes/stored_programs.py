"""Stored program texts under a REAL :class:`ResourceManager` and a :class:`StatesService`, installed on the app.

:func:`install_stored_programs` puts an in-memory provider holding the given texts behind a real
manager whose delete checks are the app's own, with the platform's delete referees, every
stored text a stored file or an uploaded jq library file of the deployment (access control off), and a
states service over the fake states store, its states and templates owned kinds of the app, where the
template, storage, states and backup doors read them. :func:`restore_backup` drives the backup restore of
a document's sections through the real core sections.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Literal

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.utils.data import jq_library_provider

from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import PLATFORM_TEMPLATE_DELETE_REFEREES, agent_holders_of
from tai42_skeleton.backup.registry import BackupRegistry
from tai42_skeleton.backup.sections import register_core_sections
from tai42_skeleton.operations.backup import import_backup
from tai42_skeleton.ownership.registry import OwnershipRegistry
from tai42_skeleton.states import backup as states_backup
from tai42_skeleton.states import db as states_db
from tai42_skeleton.states import ownership as states_ownership
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_ids_starting_with
from tai42_skeleton.template import ResourceManager

from ..states.fake_service_store import FakeStatesStore
from ..states.stored_programs import archived_programs
from .bus import FakeBus
from .jq_library_archive import archived_library
from .jq_library_rows import install_library_rows
from .memory_storage import InMemoryBytesStorage
from .served_references import no_media_of_this_deployment, unread_served_media
from .states_gate import set_states_service_gate
from .stored_file_ownership import install_held_stored_files
from .stored_use import EveryStoredIdUsable
from .template_holders import app_held_templates, fresh_referees


class InstalledPrograms(SimpleNamespace):
    """What :func:`install_stored_programs` installed."""

    store: InMemoryBytesStorage
    bus: FakeBus
    service: StatesService
    states_store: FakeStatesStore


def install_stored_programs(monkeypatch: pytest.MonkeyPatch, texts: dict[str, str]) -> InstalledPrograms:
    """Install ``texts`` in a provider behind a real manager, and a states service over the fake store, on the app."""
    store = InMemoryBytesStorage.of_texts(texts)
    bus = FakeBus()
    manager = ResourceManager(
        store,
        on_evicted=instance.app._fire_template_evicted,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
    install_held_stored_files(monkeypatch, store)
    install_library_rows(monkeypatch).own_stored(texts)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", manager)
    monkeypatch.setattr(instance.app, "_bus", bus)
    monkeypatch.setattr(tai42_app, "_impl", instance.app)
    for module in (states_db, states_backup, states_ownership):
        monkeypatch.setattr(module, "states_store_configured", lambda: True)
    set_states_service_gate(monkeypatch, configured=True)
    states_store = FakeStatesStore()
    service = StatesService(store=states_store)  # type: ignore[arg-type]
    monkeypatch.setattr(instance.app._serving_core, "_states_service", service)
    monkeypatch.setattr(states_ownership, "PostgresStatesStore", lambda: states_store)
    kinds = OwnershipRegistry()
    kinds.register(states_ownership.state_registration())
    kinds.register(states_ownership.state_template_registration())
    monkeypatch.setattr(instance.app._serving_core, "_ownership_registry", kinds)
    monkeypatch.setattr(jq_library_provider, "_provider", instance.app._jq_library)
    referees = fresh_referees(monkeypatch)
    for referee in PLATFORM_TEMPLATE_DELETE_REFEREES:
        referees.register(referee)
    return InstalledPrograms(store=store, bus=bus, service=service, states_store=states_store)


class _RestoringApp:
    """The app with ``registry`` as its backup facet; every other facet is the app's own."""

    def __init__(self, registry: BackupRegistry) -> None:
        self.backup = registry

    def __getattr__(self, name: str) -> Any:
        return getattr(instance.app, name)


async def restore_backup(
    monkeypatch: pytest.MonkeyPatch,
    sections: dict[str, Any],
    mode: Literal["skip", "overwrite"] = "overwrite",
) -> dict[str, list[str]]:
    """Restore ``sections`` through the real core sections in ``mode``: each section's errors, by name."""
    registry = BackupRegistry()
    register_core_sections(registry)
    monkeypatch.setattr(tai42_app, "_impl", _RestoringApp(registry))
    try:
        result = await import_backup({"version": 1, "sections": sections}, list(sections), mode=mode)
    finally:
        monkeypatch.setattr(tai42_app, "_impl", instance.app)
    return {name: report.errors for name, report in result.sections.items()}


def storage_rows(texts: dict[str, str]) -> dict[str, dict[str, Any]]:
    """The storage section's payload holding ``texts`` by path, each a stored file of the deployment."""
    ownership = StoredFileOwnership(owner="deployment").model_dump(mode="json")
    return {path: {"content_text": text, "content_type": None, "ownership": ownership} for path, text in texts.items()}


def template_sections(
    *templates: tuple[dict[str, Any], str | None],
    files: dict[str, str] | None = None,
    programs: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """The ``jq_library`` and ``states`` sections' payloads.

    They hold ``files`` and each ``(document, jq)`` of ``templates``.

    The documents are the ``states`` section's; the uploaded files and each template's jq file the ``jq_library``
    section's, keyed relative to the library's place. ``programs`` are the rendered texts of the templates whose
    programs are not all inline.
    """
    library: dict[str, str | dict[str, Any]] = {f"files/{key}": text for key, text in (files or {}).items()}
    library.update({f"state-templates/{document['name']}.jq": jq for document, jq in templates if jq is not None})
    return {
        "jq_library": archived_library(library),
        "states": {
            "version": 4,
            "template_programs": archived_programs(document for document, _jq in templates) | (programs or {}),
            "templates": [
                {
                    "kind": "state-template",
                    **document,
                    "id": document["name"],
                    "jq_source": jq,
                    "ownership": {"owner": "deployment"},
                }
                for document, jq in templates
            ],
            "declarations": [],
            "attachments": [],
            "aliases": [],
            "records": [],
        },
    }
