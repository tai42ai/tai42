"""The backup/restore router — the section round-trips plus the export/import
envelope and error-reporting rules.

Handlers are driven directly (the router-test pattern): the bound app impl is
swapped for a stand-in exposing the facets each section touches
(``backup``/``config``/``storage``/``sub_app``), and the two subsystems a section
reaches WITHOUT the ``tai42_app`` handle — access_control's redis provisioning and
the hooks manager — are faked at their own module seams.

Each feasible core section is round-tripped (fresh state -> export -> wipe ->
import -> state equal), and the router's envelope rules are pinned: unknown
export section -> 400, version gate -> 400, a Content-Disposition download, an
absent subsystem recorded as a section error (not a 500), an unselected section
left untouched, an unknown/failed section reported with ``ok: false``, and a
plugin-registered section flowing through both doors.
"""

from __future__ import annotations

import base64
import json
import math
from collections.abc import Iterator
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_contract.hooks import HookParams
from tai42_contract.storage import StoredObject
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_kit.backup.import_mode import current_import_mode
from tai42_kit.backup.report import section_report
from tests.config.fake_pipeline import run_store_steps

from tai42_skeleton.app import instance, template_delete_referees
from tai42_skeleton.app.build import _invalidate_policy_cache, build_app
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.backup.registry import BackupRegistry, _empty_report, defer_to_import_end
from tai42_skeleton.backup.sections import register_core_sections
from tai42_skeleton.backup.settings import backup_settings
from tai42_skeleton.middleware import body_limit
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.routers.backup import (
    export_backup,
    export_publication_files_archive,
    import_backup,
    import_publication_files_archive,
    list_sections,
)
from tai42_skeleton.storage.ownership import StoredFileOwnership

from .._fakes.access_control_gate import set_access_control, set_execution_gate
from .._fakes.app_storage import install_app_storage
from .._fakes.bus import FakeBus
from .._fakes.caller_reach import bound_caller
from .._fakes.mcp_listing import no_mcp_listing
from .._fakes.memory_storage import InMemoryBytesStorage, InMemoryTextStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .._fakes.stored_settings import serve_stored_settings
from .._fakes.templated_setting import PROMPT_ENV, prompted_settings_registered
from .._fakes.write_span import ExclusiveWriteStore
from .._http_requests import http_request
from .._http_responses import response_data, response_error, response_json, sent_body
from .._textless_errors import textless_errors
from ..access_control.conftest import install_access_control_redis, install_access_control_stores
from ..config.fake_pipeline import FakeConfigStore
from ..versioning._backup_pg import seed_versioned_documents, serve_fake_versioning_backup_pg
from ._backup_request import backup_post

# The door's edge settles the writer's exit its change owes; these tests drive the door below it.
pytestmark = pytest.mark.usefixtures("writer_exit_edge")

# -- request builders --------------------------------------------------------


def _get_req() -> Request:
    return http_request("GET", "/")


def _report(*, created: int = 0, updated: int = 0, skipped: int = 0, skipped_existing: int = 0) -> dict:
    """The section report's wire shape, defaulting every count to zero — the router tests
    assert exact reports, so this keeps them terse and one place to evolve. The platform
    reads the typed counts; ``skipped_existing`` rides the open ``details`` map, and
    ``fanout``, ``recycle``, ``roll_deferred_to`` and ``span_release_error`` are ``null``,
    ``awaiting_respawn`` is empty and ``roll_deferred`` is false for a section whose restore
    broadcasts nothing."""
    return {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": [],
        "notes": [],
        "details": {"skipped_existing": skipped_existing},
        "fanout": None,
        "recycle": None,
        "awaiting_respawn": [],
        "roll_deferred": False,
        "roll_deferred_to": None,
        "span_release_error": None,
    }


# -- subsystem fakes ---------------------------------------------------------


class _FakeConfigManager(ExclusiveWriteStore):
    """In-memory stand-in for the file config manager's env/manifest seam."""

    def __init__(self, env=None, manifest=None, manifest_preserved=None):
        super().__init__()
        self._env = env
        self._manifest = manifest
        # The preserved-tag view exported by the manifest section; defaults to the
        # plain manifest when a test does not exercise ``!ENV`` markers.
        self._manifest_preserved = manifest_preserved

    def read_env(self) -> dict[str, str]:
        if self._env is None:
            raise FileNotFoundError("no env file")
        return dict(self._env)

    def write_env(self, config: dict[str, str]) -> None:
        base = dict(self._env or {})
        base.update({k: v for k, v in config.items() if v})
        self._env = base

    def read_manifest(self) -> dict:
        if self._manifest is None:
            raise FileNotFoundError("no manifest")
        return dict(self._manifest)

    def read_manifest_preserved(self) -> dict:
        if self._manifest is None:
            raise FileNotFoundError("no manifest")
        preserved = self._manifest if self._manifest_preserved is None else self._manifest_preserved
        return dict(preserved)

    def read_defaults_manifest_preserved(self) -> dict:
        return {}

    def replace_manifest(self, document: dict) -> dict:
        # The transactional whole-document replace the manifest section imports
        # through :meth:`ConfigService.apply_replace`.
        self._manifest = dict(document)
        return dict(self._manifest)


class _FakeResourceManager:
    """The content store as the ``storage`` section reaches it, over ``provider``: by default a bytes store
    holding each of ``templates`` as UTF-8 text typed ``text/plain; charset=utf-8``."""

    has_provider = True

    def __init__(
        self,
        templates: dict[str, str] | None = None,
        *,
        provider: InMemoryBytesStorage | InMemoryTextStorage | None = None,
    ) -> None:
        if provider is None:
            provider = InMemoryBytesStorage()
            for path, content in (templates or {}).items():
                provider.put(path, content.encode("utf-8"), "text/plain; charset=utf-8")
        self.provider = provider
        self.cleared = 0

    def texts(self) -> dict[str, str]:
        return {path: self.provider.stored_bytes(path).decode("utf-8") for path in self.provider.items}

    def clear_cache(self) -> None:
        # A template restore drops the compiled cache fleet-wide; the router import
        # broadcasts ``clear_template_cache`` and this local apply runs the self entry.
        self.cleared += 1

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        await self.provider.upload_bytes(path, data, content_type)

    async def render_templated_text(self, text, locales=()) -> str:
        """The condition render, resolving a stored ``id`` against the SAME store
        the restore writes into — so a condition template that has not been
        restored yet raises exactly as the real manager does."""
        if text.id is None:
            return text.content
        if text.id not in self.provider.items:
            raise TemplateNotFoundError(text.id)
        return self.provider.stored_bytes(text.id).decode("utf-8")


async def _wipe(manager: _FakeResourceManager) -> None:
    """Delete every object of ``manager``'s store."""
    for path in list(manager.provider.items):
        await manager.provider.delete(path)


def _stored(manager: _FakeResourceManager) -> dict[str, StoredObject]:
    """Each object of ``manager``'s bytes store: its bytes and its stored type."""
    provider = manager.provider
    assert isinstance(provider, InMemoryBytesStorage)
    return provider.stored_objects()


class _FakeRouteConfig:
    def __init__(self, tools, transport="http"):
        self.tools = tools
        self.transport = transport

    def model_dump(self) -> dict:
        return {"tools": self.tools, "transport": self.transport}


class _FakeSubAppRouter:
    def __init__(self, routes=None):
        self.routes = dict(routes or {})

    async def bind_route(self, slug, tools, transport="http"):
        self.routes[slug] = _FakeRouteConfig(tools, transport)


def _registry() -> BackupRegistry:
    registry = BackupRegistry()
    register_core_sections(registry)
    return registry


@pytest.fixture(autouse=True)
def _no_mount_change_listeners(monkeypatch):
    """No mount-change listener by default, so a sub-MCP restore reads the section's own
    report; the test of the policy-cache invalidation wires the composition root's listener."""
    from tai42_skeleton.sub_mcp import service as sub_mcp_service

    monkeypatch.setattr(sub_mcp_service, "_mount_change_listeners", [])


class _StorageFacet:
    """The storage facet the ``storage`` section reads: the resource manager, asked for its provider at each read."""

    def __init__(self, manager: Any) -> None:
        self.resource_manager = manager

    @property
    def provider(self) -> Any:
        return self.resource_manager.provider


def _storage(manager: Any) -> _StorageFacet:
    return _StorageFacet(manager)


@pytest.fixture
def records(monkeypatch) -> MemoryStoredFileOwnership:
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


def _own_every_object(records: MemoryStoredFileOwnership, manager: _FakeResourceManager) -> None:
    """Stage each object ``manager`` holds as a stored file of the deployment."""
    for path in manager.provider.items:
        records.own(path)


def _row(**content: object) -> dict[str, object]:
    """A ``storage`` section row: its content fields and the stored file's record."""
    return {**content, "ownership": StoredFileOwnership(owner="deployment").model_dump(mode="json")}


def _install(monkeypatch, *, registry=None, **facets) -> SimpleNamespace:
    # The manifest/env sections import through ``ConfigService.from_app()``, which
    # resolves the admin reload seam off ``tai42_app`` and the worker bus off the app
    # singleton — wire a local-reload admin and a recording bus so a restore runs the
    # real pipeline (validate + reload + broadcast) against the faked config manager.
    async def reload_config() -> dict[str, Any]:
        return {"status": "ok", "reloaded": True}

    async def reload_from(
        *_args: object, persist: Any = None, settled: Any = None, **_kwargs: object
    ) -> dict[str, Any]:
        await run_store_steps(persist, settled)
        return await reload_config()

    facets.setdefault(
        "admin",
        SimpleNamespace(reload_config=reload_config, reload_from=reload_from, served_mcp_names=no_mcp_listing),
    )
    impl = SimpleNamespace(backup=registry or _registry(), **facets)
    monkeypatch.setattr(tai42_app, "_impl", impl)
    if "storage" in facets:
        # The stored file's create asks the app's provider whether a key holds an object.
        manager = facets["storage"].resource_manager
        monkeypatch.setattr(
            instance.app._storage_registry, "_provider", manager.provider if manager.has_provider else None
        )
    if "sub_app" in facets:
        # The store-first service binds through the process app's own router.
        monkeypatch.setattr(build_app(), "_mcp_sub_app_router", facets["sub_app"].mcp_sub_app_router)
    monkeypatch.setattr(instance.app, "_bus", FakeBus(origin="serve-test"))
    return impl


# -- GET /api/backup/sections ------------------------------------------------


async def test_sections_lists_core_sections_with_secret_flags(monkeypatch):
    _install(monkeypatch)
    resp = await list_sections(_get_req())
    assert resp.status_code == 200
    sections = response_data(resp)
    by_name = {s["name"]: s["secret"] for s in sections}
    # Exactly the registered core sections, in their replay order: ``env`` restores before ``manifest``, whose
    # markers it resolves, ``manifest`` before ``storage``, whose provider it names, ``storage`` before every other
    # section naming a stored file, ``jq_library`` before ``states``, ``states`` before every section that restores
    # a binding, the variables before the connectors naming them, the sandbox profiles before every section naming
    # one, the connectors before every section naming a connection, and the versioned documents before the
    # publications' settings and before every section naming an agent or a preset.
    assert [s["name"] for s in sections] == [
        "env",
        "manifest",
        "storage",
        "jq_library",
        "access_control",
        "person_limits",
        "media_formats",
        "variables",
        "sandbox_profiles",
        "connector_categories",
        "connectors",
        "connector_connections",
        "connector_oauth_clients",
        "sub_mcp",
        "states",
        "versioned_documents",
        "publication_settings",
        "webhooks",
        "conversations",
        "conversation_target_config",
        "schedules",
        "tool_meta",
    ]
    assert by_name["states"] is False
    assert by_name["manifest"] is False
    assert by_name["env"] is True
    assert by_name["access_control"] is True
    assert by_name["storage"] is False
    # Secret sections carry the flag so the export credential gate applies.
    assert by_name["schedules"] is True
    assert by_name["connector_connections"] is True
    assert by_name["variables"] is True
    # A person's override is limits and reaches keyed by the person's id.
    assert by_name["person_limits"] is False
    # A conversion is two formats, a tool's name and its owner's id.
    assert by_name["media_formats"] is False
    # A sandbox profile and a custom connector's record hold no secret.
    assert by_name["sandbox_profiles"] is False
    assert by_name["connectors"] is False
    # The stored OAuth clients carry sealed client secrets.
    assert by_name["connector_oauth_clients"] is True
    # The versioned-document store covers secret-bearing bodies (preset kwargs,
    # AC-policy conditions), so its one kind-agnostic section is flagged secret.
    assert by_name["versioned_documents"] is True
    # A publication's settings name tools, a profile, a target and a domain, and the token of a link.
    assert by_name["publication_settings"] is False
    # The connector categories are public grouping metadata — no secrets — so the
    # section is not flagged.
    assert by_name["connector_categories"] is False
    # The tool-metadata overlay is organizational data (no credentials), so its
    # section exports default-ON, not secret-gated.
    assert by_name["tool_meta"] is False
    # The routing rows' export equals the grantable route-list read (each row's
    # callback_secret is excluded and re-minted on import), so it is not flagged.
    assert by_name["conversations"] is False
    # The per-target config is plain operator config with no credentials — not flagged.
    assert by_name["conversation_target_config"] is False


# -- manifest / env round-trips (sync sections) ------------------------------


async def _import_env_and_manifest(monkeypatch, env: dict[str, str]) -> tuple[dict[str, Any], FakeConfigStore]:
    """One import of ``env`` and a manifest reading ``SAMPLE_URL`` with no default onto an empty store."""
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    _install(monkeypatch, config=SimpleNamespace(config_manager=store))
    document = {"version": 1, "sections": {"manifest": _READS_SAMPLE_URL, "env": env}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["manifest", "env"]})))
    return data, store


_READS_SAMPLE_URL = {"mcp": [{"title": "x", "config": {"url": "!ENV ${SAMPLE_URL}"}}]}


async def test_a_manifest_restores_with_the_env_its_markers_read(monkeypatch):
    data, store = await _import_env_and_manifest(monkeypatch, {"SAMPLE_URL": "http://x"})

    assert data["ok"] is True, data
    assert (data["sections"]["env"]["created"], data["sections"]["manifest"]["updated"]) == (1, 1)
    assert store.env == {"SAMPLE_URL": "http://x"}
    assert store.manifest == _READS_SAMPLE_URL


async def test_a_manifest_restores_with_the_env_that_marks_what_its_marker_reads_secret(monkeypatch):
    env = {"SAMPLE_URL": "http://x", "TAI_ENV_SECRET_KEYS": "SAMPLE_URL"}
    data, store = await _import_env_and_manifest(monkeypatch, env)

    assert data["ok"] is True, data
    assert store.env == env
    assert store.manifest == _READS_SAMPLE_URL
    assert store.events.index("write_env") < store.events.index("replace_manifest")


async def test_manifest_roundtrip(monkeypatch):
    manifest = {"mcp": [{"title": "x", "config": {"url": "http://x"}}]}
    cm = _FakeConfigManager(manifest=manifest)
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))

    doc = response_json(await export_backup(backup_post({"sections": ["manifest"]})))
    assert doc["sections"]["manifest"] == manifest

    cm._manifest = {}  # wipe
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["manifest"]})))
    assert data["ok"] is True
    section = data["sections"]["manifest"]
    # The section keeps its existing keys and GAINS the per-origin fleet report; the
    # restore applies immediately through the pipeline (validate + reload + broadcast).
    assert {k: section[k] for k in ("created", "updated", "skipped", "errors")} == {
        "created": 0,
        "updated": 1,
        "skipped": 0,
        "errors": [],
    }
    assert section["fanout"]["mode"] == "local-only"
    assert section["span_release_error"] is None
    assert cm._manifest == manifest


async def test_an_import_on_a_leaving_worker_is_refused_whole(monkeypatch):
    manifest = {"mcp": [{"title": "x", "config": {"url": "http://x"}}]}
    cm = _FakeConfigManager(env={"SAMPLE_KEY": "1"}, manifest=manifest)
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    doc = response_json(await export_backup(backup_post({"sections": ["manifest", "env"]})))
    cm._manifest, cm._env = {}, {}  # wipe
    bus = instance.app.bus
    assert bus.decide_departure("a fleet recycle op") is None

    resp = await import_backup(backup_post({"document": doc, "sections": ["manifest", "env"]}))

    # The whole import is refused before any section runs: no 200 report, nothing restored.
    assert resp.status_code == 503
    assert response_json(resp) == {
        "error": "leaving — this worker is leaving (a fleet recycle op) and begins no change; retry shortly",
        "leaving": "a fleet recycle op",
    }
    assert (cm._manifest, cm._env) == ({}, {})
    assert bus.exit_deferred is None


async def test_manifest_restore_whose_span_fails_to_release_reports_it_on_the_section(monkeypatch):
    manifest = {"mcp": [{"title": "x", "config": {"url": "http://x"}}]}
    cm = _FakeConfigManager(manifest={})
    cm.fail_exit = OSError("releasing the span failed")
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    document = {"version": 1, "sections": {"manifest": manifest}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["manifest"]})))
    section = data["sections"]["manifest"]
    assert section["errors"] == []
    assert section["fanout"]["mode"] == "local-only"
    assert section["span_release_error"] == "the store's write span: OSError: releasing the span failed"
    assert cm._manifest == manifest


async def test_env_restore_whose_span_fails_to_release_reports_it_on_the_section(monkeypatch):
    cm = _FakeConfigManager(env={"A": "old"})
    cm.fail_exit = OSError("releasing the span failed")
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    document = {"version": 1, "sections": {"env": {"A": "1", "B": "2"}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["env"]})))
    section = data["sections"]["env"]
    assert section["errors"] == []
    assert section["fanout"]["mode"] == "local-only"
    assert section["span_release_error"] == "the store's write span: OSError: releasing the span failed"
    assert cm._env == {"A": "1", "B": "2"}


async def test_manifest_import_invalid_document_reports_error_and_leaves_store_untouched(monkeypatch):
    # A restore now validates through the pipeline BEFORE persisting: an invalid
    # document raises inside ``apply_replace`` (nothing persisted), and the router
    # records it as this section's error rather than corrupting the stored manifest.
    original = {"mcp": [{"title": "keep", "config": {"url": "http://keep"}}]}
    cm = _FakeConfigManager(manifest=dict(original))
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    document = {"version": 1, "sections": {"manifest": {"tools": "not-a-list"}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["manifest"]})))
    assert data["ok"] is False
    assert data["sections"]["manifest"]["errors"]  # the validation failure is surfaced
    assert cm._manifest == original  # store untouched


async def test_manifest_import_schema_break_reports_the_field_path_never_the_value(monkeypatch):
    original = {"mcp": [{"title": "keep", "config": {"url": "http://keep"}}]}
    cm = _FakeConfigManager(manifest=dict(original))
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    broken = {"mcp": [{"config": {"url": "http://x", "headers": {"Authorization": "s3cr3t-token"}}}]}
    document = {"version": 1, "sections": {"manifest": broken}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["manifest"]})))
    assert data["sections"]["manifest"]["errors"] == ["mcp.0.title: Field required"]
    assert cm._manifest == original


async def test_manifest_export_carries_preserved_env_marker_not_secret(monkeypatch):
    # The non-secret manifest section must export the PRESERVED-tag view: an
    # ``!ENV`` placeholder travels as its literal marker string, never the resolved
    # secret, so no live secret leaks into a section the UI presents as non-secret.
    cm = _FakeConfigManager(
        manifest={"auth": {"token": "super-secret-value"}},
        manifest_preserved={"auth": {"token": "!ENV ${SOME_VAR}"}},
    )
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))

    doc = response_json(await export_backup(backup_post({"sections": ["manifest"]})))
    section = doc["sections"]["manifest"]
    assert section == {"auth": {"token": "!ENV ${SOME_VAR}"}}
    # JSON-safe and the resolved secret is absent from the exported section.
    assert "super-secret-value" not in json.dumps(section)


async def test_env_roundtrip_and_created_updated_counts(monkeypatch):
    cm = _FakeConfigManager(env={"A": "1", "B": "2"})
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))

    doc = response_json(await export_backup(backup_post({"sections": ["env"]})))
    assert doc["sections"]["env"] == {"A": "1", "B": "2"}

    cm._env = {"A": "old"}  # A pre-exists (update), B is new (create)
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["env"]})))
    assert data["ok"] is True
    section = data["sections"]["env"]
    assert {k: section[k] for k in ("created", "updated", "skipped", "errors")} == {
        "created": 1,
        "updated": 1,
        "skipped": 0,
        "errors": [],
    }
    # The env restore applied immediately through the pipeline and carries the fleet report.
    assert section["fanout"]["mode"] == "local-only"
    assert cm._env == {"A": "1", "B": "2"}


async def test_secret_section_absent_from_export_unless_requested(monkeypatch):
    cm = _FakeConfigManager(env={"A": "1"}, manifest={"mcp": []})
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    doc = response_json(await export_backup(backup_post({"sections": ["manifest"]})))
    assert "manifest" in doc["sections"]
    assert "env" not in doc["sections"]


# -- access_control round-trip (redis provisioning faked) --------------------


async def test_access_control_roundtrip_mints_new_keys(monkeypatch):

    from tai42_skeleton.access_control import api_key_lifecycle, management

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    # The POLICY store is Postgres; the identity record + live context are Redis.
    source_pg = FakeAccessControlPg()
    source_redis = FakeRedis()
    install_access_control_stores(monkeypatch, source_pg, source_redis)
    source_pg.add_principal("owner1")
    await management.add_url_to_scope("scope-a", "/api/x")
    await api_key_lifecycle.add_user_api_key("user1", "first key", ["scope-a"], owner_user_id="owner1")

    _install(monkeypatch)
    doc = response_json(await export_backup(backup_post({"sections": ["access_control"]})))
    section = doc["sections"]["access_control"]
    assert section["scopes"] == {"/api/x": "scope-a"}
    assert any(token["user_id"] == "user1" for token in section["tokens"])

    # Restore into a fresh (wiped) store + Redis.
    target_pg = FakeAccessControlPg()
    target_redis = FakeRedis()
    install_access_control_stores(monkeypatch, target_pg, target_redis)
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["access_control"]})))
    assert data["ok"] is True
    report = data["sections"]["access_control"]
    minted = report["details"]["new_api_keys"]
    assert len(minted) == 1
    assert minted[0]["user_id"] == "user1"
    assert minted[0]["description"] == "first key"
    assert minted[0]["api_key"].startswith("sk-")

    assert await management.get_all_existing_scopes() == {"/api/x": "scope-a"}


# -- sub_mcp round-trip ------------------------------------------------------


async def test_sub_mcp_roundtrip(monkeypatch):
    # Backup export/import go through the DURABLE store (the source of truth), with
    # the service binding restored registrations into the local router too.
    from tai42_contract.sub_mcp import RouteConfig

    from tai42_skeleton.sub_mcp import store as sub_mcp_store

    seeded = sub_mcp_store.InMemorySubMcpStore()
    await seeded.save_route("slug1", RouteConfig(tools=["tool_a"], transport="http"))
    monkeypatch.setattr(sub_mcp_store, "_IN_MEMORY_STORE", seeded)
    router = _FakeSubAppRouter()
    _install(monkeypatch, sub_app=SimpleNamespace(mcp_sub_app_router=router))

    doc = response_json(await export_backup(backup_post({"sections": ["sub_mcp"]})))
    assert doc["sections"]["sub_mcp"] == {"slug1": {"tools": ["tool_a"], "transport": "http"}}

    # Restore into a FRESH (empty) store + router: the slug is not present, so the
    # import is a create, and the service persists it to the store AND binds it locally.
    fresh = sub_mcp_store.InMemorySubMcpStore()
    monkeypatch.setattr(sub_mcp_store, "_IN_MEMORY_STORE", fresh)
    router.routes = {}
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["sub_mcp"]})))
    assert data["ok"] is True
    assert data["sections"]["sub_mcp"] == _report(created=1)
    assert router.routes["slug1"].tools == ["tool_a"]
    restored = await fresh.get_route("slug1")
    assert restored is not None
    assert restored.tools == ["tool_a"]


async def test_sub_mcp_restore_bumps_the_policy_version_once_per_restored_slug(monkeypatch):
    # A restored mount is a reachable surface: the sub-MCP write chokepoint announces each
    # durable mount change to the listener the composition root wires, so warm capability
    # projections re-read the restored mount set.
    from tai42_skeleton.access_control.settings import access_control_settings
    from tai42_skeleton.sub_mcp import service as sub_mcp_service
    from tai42_skeleton.sub_mcp import store as sub_mcp_store

    from ..access_control.conftest import FakeRedis

    # The policy version is bumped only with access control on.
    set_access_control(monkeypatch, enable=True)
    redis = FakeRedis(strings={})
    install_access_control_redis(monkeypatch, redis)
    monkeypatch.setattr(sub_mcp_service, "_mount_change_listeners", [])
    sub_mcp_service.on_mount_changed(_invalidate_policy_cache)
    monkeypatch.setattr(sub_mcp_store, "_IN_MEMORY_STORE", sub_mcp_store.InMemorySubMcpStore())
    _install(monkeypatch, sub_app=SimpleNamespace(mcp_sub_app_router=_FakeSubAppRouter()))

    document = {
        "version": 1,
        "sections": {
            "sub_mcp": {
                "slug1": {"tools": ["tool_a"], "transport": "http"},
                "slug2": {"tools": ["tool_b"], "transport": "http"},
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["sub_mcp"]})))
    assert data["ok"] is True
    assert int(redis._strings[access_control_settings().policy_version_key]) == 2


def _wire_access_control_restore(monkeypatch):
    """A fresh fake policy store and Redis behind the access-control section, access control on; returns the Redis."""
    set_access_control(monkeypatch, enable=True)

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    redis = FakeRedis(strings={})
    install_access_control_stores(monkeypatch, FakeAccessControlPg(), redis)
    _install(monkeypatch)
    return redis


async def test_access_control_restore_invalidates_the_policy_cache_once(monkeypatch):
    from tai42_skeleton.access_control import management
    from tai42_skeleton.access_control.settings import access_control_settings

    redis = _wire_access_control_restore(monkeypatch)
    document = {
        "version": 1,
        "sections": {"access_control": {"scopes": {"/api/x": "scope-a", "/api/y": "scope-b"}, "tokens": {}}},
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    assert data["ok"] is True
    assert await management.get_all_existing_scopes() == {"/api/x": "scope-a", "/api/y": "scope-b"}
    assert int(redis._strings[access_control_settings().policy_version_key]) == 1


async def test_access_control_restore_refuses_two_urls_with_one_canonical_route(monkeypatch):
    from tai42_skeleton.access_control import management
    from tai42_skeleton.access_control.settings import access_control_settings

    redis = _wire_access_control_restore(monkeypatch)
    document = {
        "version": 1,
        "sections": {"access_control": {"scopes": {"/api/x": "scope-a", "/api//x/": "scope-b"}, "tokens": {}}},
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    assert data["ok"] is False
    assert data["sections"]["access_control"]["errors"] == [
        "access_control archive maps '/api/x' and '/api//x/' to one canonical route '/api/x'; refusing to restore"
    ]
    # Refused before the first write: nothing restored, nothing to invalidate.
    assert await management.get_all_route_mappings() == {}
    assert access_control_settings().policy_version_key not in redis._strings


async def test_access_control_restore_refuses_an_archive_url_with_no_canonical_form(monkeypatch):
    from tai42_skeleton.access_control import management

    _wire_access_control_restore(monkeypatch)
    document = {"version": 1, "sections": {"access_control": {"scopes": {"/api/%00x": "scope-a"}, "tokens": {}}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    assert data["ok"] is False
    assert "contains a NUL, control, or backslash byte" in data["sections"]["access_control"]["errors"][0]
    assert await management.get_all_route_mappings() == {}


async def test_access_control_skip_restore_matches_a_stored_row_by_its_canonical_form(monkeypatch):
    from tai42_skeleton.access_control import management

    _wire_access_control_restore(monkeypatch)
    await management.add_url_to_scope("scope-live", "/api/x")
    document = {"version": 1, "sections": {"access_control": {"scopes": {"/api/x/": "scope-a"}, "tokens": {}}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    assert data["ok"] is True
    assert data["sections"]["access_control"]["details"]["skipped_existing"] == 1
    assert await management.get_all_route_mappings() == {"/api/x": "scope-live"}


# -- webhooks round-trip (hooks manager faked) -------------------------------


async def test_webhooks_roundtrip(monkeypatch, execution_gate_off):
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings

    source = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: source)
    await source.register(
        HookParams(
            owner="deployment",
            name="h1",
            topic="t1",
            target_kind="tool",
            target_name="mytool",
            runs_as=None,
            runs_as_fingerprint=None,
        )
    )

    _install(monkeypatch)
    doc = response_json(await export_backup(backup_post({"sections": ["webhooks"]})))
    # The webhooks section is now an ENVELOPE; an in-memory deployment holds no
    # trigger links, so the trigger halves are truthfully empty.
    section = doc["sections"]["webhooks"]
    assert [h["name"] for h in section["hooks"]] == ["h1"]
    assert section["trigger_links"] == []
    assert section["tombstones"] == []

    target = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: target)
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["webhooks"]})))
    assert data["ok"] is True
    assert data["sections"]["webhooks"] == _report(created=1)
    assert set((await target.list_hooks()).keys()) == {"h1"}


async def test_import_restores_condition_templates_before_the_hooks_that_render_them(monkeypatch):
    """A hook bound to a key whose policy condition names a stored template by id
    restores from a document that also carries the template — the replay order is what
    makes the runs_as scan able to render it."""

    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings

    from ..access_control.conftest import FakeAccessControlPg
    from ..access_control.conftest import FakeRedis as FakeAccessControlRedis

    pg = FakeAccessControlPg()
    # The key's condition names a stored template by id, exactly as a real host's
    # stored-template condition does.
    pg.add_policy("svc", ["a"], condition={"id": "policies/svc.j2"}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-svc"})
    install_access_control_stores(monkeypatch, pg, FakeAccessControlRedis())
    set_execution_gate(monkeypatch, enable=True)

    target = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: target)
    manager = _FakeResourceManager()
    _install(monkeypatch, storage=_storage(manager))

    document = {
        "version": 1,
        "sections": {
            "storage": {"policies/svc.j2": _row(content_text=".context.used < 10", content_type=None)},
            "webhooks": {
                "hooks": [
                    {
                        "name": "h1",
                        "topic": "t1",
                        "owner": "svc",
                        "target_kind": "tool",
                        "target_name": "mytool",
                        "runs_as": "svc",
                        "runs_as_fingerprint": "fp-svc",
                    }
                ],
                "topic_verifiers": {},
                "trigger_links": [],
                "tombstones": [],
            },
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["webhooks", "storage"]})))
    assert data["ok"] is True
    assert data["sections"]["webhooks"] == _report(created=1)
    assert set((await target.list_hooks()).keys()) == {"h1"}


# -- storage round-trip ------------------------------------------------------


async def test_storage_roundtrip(monkeypatch, records):
    manager = _FakeResourceManager({"greeting.j2": "hello {{ name }}"})
    _own_every_object(records, manager)
    _install(monkeypatch, storage=_storage(manager))

    doc = response_json(await export_backup(backup_post({"sections": ["storage"]})))
    assert doc["sections"]["storage"] == {
        "greeting.j2": _row(content_text="hello {{ name }}", content_type="text/plain; charset=utf-8")
    }

    await _wipe(manager)
    records.records.clear()
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["storage"]})))
    assert data["ok"] is True
    # A restore that wrote keys drops the compiled cache fleet-wide; the section report
    # carries the eviction fan-out, as the manifest/env sections do.
    storage_report = data["sections"]["storage"]
    assert storage_report.pop("fanout")["mode"] == "local-only"
    expected = _report(created=1)
    del expected["fanout"]
    assert storage_report == expected
    assert manager.cleared == 1
    assert _stored(manager) == {
        "greeting.j2": StoredObject(data=b"hello {{ name }}", content_type="text/plain; charset=utf-8")
    }


_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"


async def test_storage_roundtrip_carries_a_binary_object_beside_a_text_one(monkeypatch, records):
    # One object that is not UTF-8 text never empties the section: it travels base64-encoded
    # beside the text template and both restore byte-equal with their content types.
    provider = InMemoryBytesStorage()
    provider.put("greeting.j2", b"hello {{ name }}", "text/plain; charset=utf-8")
    provider.put("logo.png", _PNG, "image/png")
    manager = _FakeResourceManager(provider=provider)
    _own_every_object(records, manager)
    _install(monkeypatch, storage=_storage(manager))

    doc = response_json(await export_backup(backup_post({"sections": ["storage"]})))
    assert doc["errors"] == {}
    assert doc["sections"]["storage"] == {
        "greeting.j2": _row(content_text="hello {{ name }}", content_type="text/plain; charset=utf-8"),
        "logo.png": _row(content_base64=base64.b64encode(_PNG).decode("ascii"), content_type="image/png"),
    }

    stored = _stored(manager)
    await _wipe(manager)
    records.records.clear()
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["storage"]})))
    assert data["ok"] is True
    assert data["sections"]["storage"]["created"] == 2
    assert _stored(manager) == stored


async def test_storage_import_malformed_entries_are_per_path_rejections(monkeypatch):
    manager = _FakeResourceManager()
    _install(monkeypatch, storage=_storage(manager))

    entries = {
        "bare.j2": "a bare string",
        "both.j2": _row(content_text="a", content_base64="YQ==", content_type=None),
        "badb64.bin": _row(content_base64="not base64!", content_type=None),
        "ok.j2": _row(content_text="fine", content_type="text/plain"),
    }
    doc = {"version": 1, "sections": {"storage": entries}}
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["storage"]})))
    assert data["ok"] is False
    report = data["sections"]["storage"]
    assert (report["created"], report["skipped"]) == (1, 3)
    assert report["errors"] == [
        "template 'bare.j2': entry must be an object carrying content_text or content_base64",
        "template 'both.j2': entry must carry exactly one of content_text or content_base64",
        "template 'badb64.bin': content_base64 is not valid base64 (Only base64 data is allowed)",
    ]
    assert _stored(manager) == {"ok.j2": StoredObject(data=b"fine", content_type="text/plain")}


async def test_storage_import_binary_onto_a_text_only_store_is_a_per_path_rejection(monkeypatch):
    manager = _FakeResourceManager(provider=InMemoryTextStorage())
    _install(monkeypatch, storage=_storage(manager))

    entries = {
        "logo.png": _row(content_base64=base64.b64encode(_PNG).decode("ascii"), content_type="image/png"),
        "greeting.j2": _row(content_text="hello", content_type="text/plain"),
    }
    doc = {"version": 1, "sections": {"storage": entries}}
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["storage"]})))
    assert data["ok"] is False
    report = data["sections"]["storage"]
    assert (report["created"], report["skipped"]) == (1, 1)
    assert report["errors"] == [
        "template 'logo.png': the storage provider holds text only and cannot store this object"
    ]
    assert manager.texts() == {"greeting.j2": "hello"}


async def test_storage_import_skips_traversal_key(monkeypatch):
    # An untrusted backup carrying a traversal key must be rejected per-key: the
    # unsafe key is skipped with a report error + log, the safe key still uploads,
    # and one bad key never aborts the restore.
    manager = _FakeResourceManager()
    _install(monkeypatch, storage=_storage(manager))

    entries = {
        "../../evil": _row(content_text="x", content_type=None),
        "ok/name.j2": _row(content_text="y", content_type=None),
    }
    doc = {"version": 1, "sections": {"storage": entries}}
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["storage"]})))
    # A per-key skip surfaces in the report (so ``ok`` is False), but the restore is
    # NOT aborted — the safe key still imports.
    assert data["ok"] is False
    report = data["sections"]["storage"]
    assert report["created"] == 1
    assert report["skipped"] == 1
    assert len(report["errors"]) == 1
    assert "../../evil" in report["errors"][0]
    # Exactly the safe key was uploaded; the traversal key never reached the store.
    assert manager.texts() == {"ok/name.j2": "y"}


# -- absent/failing subsystem is a section error, not a 500 ------------------


@textless_errors
async def test_an_export_that_raises_with_no_text_is_told_by_its_type(monkeypatch, error):
    async def raises(name: str) -> Any:
        raise error

    sections = [SimpleNamespace(name="broken", secret=False)]
    _install(monkeypatch, registry=SimpleNamespace(sections=lambda: sections, export_section=raises))
    document = response_json(await export_backup(backup_post({"sections": ["broken"]})))
    assert (document["sections"], document["errors"]) == ({}, {"broken": type(error).__name__})


async def test_export_absent_subsystem_records_section_error_not_500(monkeypatch):
    # A section whose exporter raises (its backing subsystem is absent) is
    # recorded per-section into the document's ``errors`` and omitted from
    # ``sections`` — the export still returns a download, never a 500.
    registry = _registry()

    def _absent_exporter():
        raise RuntimeError("backing subsystem is not installed")

    registry.register_section("absent", _absent_exporter, lambda _payload: _empty_report())
    _install(monkeypatch, registry=registry)

    resp = await export_backup(backup_post({"sections": ["absent"]}))
    assert resp.status_code == 200
    assert resp.headers["Content-Disposition"].startswith("attachment; filename=")
    doc = response_json(resp)
    assert "absent" not in doc["sections"]
    assert "backing subsystem is not installed" in doc["errors"]["absent"]


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        (date(2024, 1, 2), "date is not JSON serializable"),
        (math.nan, "not JSON compliant"),
        ("\ud800", "surrogates not allowed"),
    ],
    ids=["a date", "nan", "a lone surrogate"],
)
async def test_an_exported_section_with_no_json_is_named_and_the_others_are_exported(monkeypatch, value, refusal):
    manifest = {"mcp": [], "note": value}
    cm = _FakeConfigManager(env={"KEY": "ü"}, manifest=manifest)
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))

    resp = await export_backup(backup_post({"sections": ["manifest", "env"]}))

    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "application/json"
    document = response_json(resp)
    assert list(document) == ["version", "created_at", "sections", "errors"]
    assert document["sections"] == {"env": {"KEY": "ü"}}
    assert list(document["errors"]) == ["manifest"]
    assert refusal in document["errors"]["manifest"]


def _no_provider_storage() -> _StorageFacet:
    """The storage facet with a REAL resource manager and no storage provider registered (dead by default)."""
    from tai42_skeleton.template import ResourceManager

    from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
    from .._fakes.stored_use import EveryStoredIdUsable
    from .._fakes.template_holders import app_held_templates

    manager = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    return _storage(manager)


async def test_storage_export_without_a_provider_records_the_storage_message_as_the_section_error(monkeypatch):
    _install(monkeypatch, storage=_no_provider_storage())

    resp = await export_backup(backup_post({"sections": ["storage"]}))
    assert resp.status_code == 200
    doc = response_json(resp)
    assert "storage" not in doc["sections"]
    assert doc["errors"] == {"storage": "storage needs a storage-provider plugin"}


async def test_storage_import_without_a_provider_reports_the_storage_message(monkeypatch):
    _install(monkeypatch, storage=_no_provider_storage())
    document = {"version": 1, "sections": {"storage": {"a.j2": _row(content_text="hi")}}}

    data = response_data(await import_backup(backup_post({"document": document, "sections": ["storage"]})))
    assert data["ok"] is False
    assert data["sections"]["storage"]["errors"] == ["storage needs a storage-provider plugin"]


# -- access_control pattern + validation -------------------------------------


async def test_access_control_pattern_scoped_route_round_trips(monkeypatch):

    from tai42_skeleton.access_control import management

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    source = FakeRedis()
    install_access_control_stores(monkeypatch, FakeAccessControlPg(), source)
    await management.add_url_to_scope("scope-a", "/events/{id}", pattern=r"/events/\d+")

    _install(monkeypatch)
    doc = response_json(await export_backup(backup_post({"sections": ["access_control"]})))
    section = doc["sections"]["access_control"]
    assert section["scopes"] == {"/events/{id}": "scope-a"}
    assert section["patterns"] == {"/events/{id}": r"/events/\d+"}

    # Restore into a fresh (wiped) store — the dynamic pattern comes back so a
    # pattern-scoped route re-authorizes exactly as before the backup.
    target = FakeRedis()
    install_access_control_stores(monkeypatch, FakeAccessControlPg(), target)
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["access_control"]})))
    assert data["ok"] is True
    assert await management.get_all_existing_scopes() == {"/events/{id}": "scope-a"}
    assert await management.get_all_existing_patterns() == {"/events/{id}": r"/events/\d+"}


async def test_access_control_public_route_round_trips(monkeypatch):

    from tai42_skeleton.access_control import management

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    source = FakeRedis()
    install_access_control_stores(monkeypatch, FakeAccessControlPg(), source)
    from tai42_skeleton.access_control.settings import access_control_settings

    marker = access_control_settings().public_resource_id
    # An operator-set explicit public mapping (value ``public_resource_id``).
    await management.add_url_to_scope(marker, "/api/public")

    _install(monkeypatch)
    doc = response_json(await export_backup(backup_post({"sections": ["access_control"]})))
    section = doc["sections"]["access_control"]
    # The public route is carried in the backup, not dropped by the non-public filter.
    assert section["scopes"]["/api/public"] == marker

    # Restore into a fresh (wiped) store — the public route comes back public,
    # never silently reverting to protected.
    target = FakeRedis()
    install_access_control_stores(monkeypatch, FakeAccessControlPg(), target)
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["access_control"]})))
    assert data["ok"] is True
    assert await management.get_all_route_mappings() == {"/api/public": marker}


async def test_access_control_import_restores_a_marker_mapping_as_a_pin(monkeypatch):
    # A restored marker-valued mapping is a public pin, with the pin's checks — the marker is a
    # column value, not a scope — and the archive's routes are placed as one change.
    from tai42_skeleton.access_control import management
    from tai42_skeleton.access_control.settings import access_control_settings

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    pg = FakeAccessControlPg()
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    marker = access_control_settings().public_resource_id

    placed: list[list[tuple[str, str, str | None]]] = []
    orig_place = management.place_routes

    async def spy_place(routes):
        placed.append([tuple(route) for route in routes])
        return await orig_place(routes)

    monkeypatch.setattr(management, "place_routes", spy_place)
    _install(monkeypatch)

    document = {
        "version": 1,
        "sections": {
            "access_control": {
                "scopes": {"/pub": marker, "/prot": "scope-a", "/api/auth/api-keys": marker},
                "patterns": {"/pub": r"/pub/\d+"},
                "tokens": [],
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    # A page under a reserved prefix is refused as a pin of it is.
    errors = data["sections"]["access_control"]["errors"]
    assert len(errors) == 1
    assert "reserved" in errors[0]
    # The public route's dynamic pattern goes with it, not dropped.
    assert placed == [[("/pub", marker, r"/pub/\d+"), ("/prot", "scope-a", None)]]
    assert pg.route("/pub")["scope_id"] == marker
    assert await management.get_all_existing_patterns() == {"/pub": r"/pub/\d+"}


async def test_access_control_import_rejects_blank_user_id(monkeypatch):

    from ..access_control.conftest import FakeRedis

    target = FakeRedis()
    install_access_control_redis(monkeypatch, target)
    _install(monkeypatch)

    document = {
        "version": 1,
        "sections": {
            "access_control": {
                "scopes": {},
                "patterns": {},
                "tokens": [{"user_id": "", "description": "blank"}],
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    # A corrupt token with an empty user id is a loud per-section rejection, not a
    # silent record written under a blank id.
    assert data["ok"] is False
    report = data["sections"]["access_control"]
    assert report["skipped"] == 1
    assert report["details"]["new_api_keys"] == []
    assert any("user_id" in err for err in report["errors"])


# -- envelope + error-reporting rules ----------------------------------------


async def test_export_unknown_section_is_400(monkeypatch):
    _install(monkeypatch)
    resp = await export_backup(backup_post({"sections": ["not_a_section"]}))
    assert resp.status_code == 400
    assert "unknown section" in response_error(resp)


async def test_export_sets_attachment_content_disposition(monkeypatch):
    cm = _FakeConfigManager(manifest={"mcp": []})
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    resp = await export_backup(backup_post({"sections": ["manifest"]}))
    assert resp.headers["Content-Disposition"].startswith('attachment; filename="tai-backup-')
    assert resp.headers["Content-Disposition"].endswith('.json"')


async def test_import_rejects_wrong_document_version(monkeypatch):
    _install(monkeypatch)
    document = {"version": 2, "sections": {"manifest": {}}}
    resp = await import_backup(backup_post({"document": document, "sections": ["manifest"]}))
    assert resp.status_code == 400
    assert "version" in response_error(resp)


async def test_import_ignores_unselected_section(monkeypatch):
    cm = _FakeConfigManager(env={"A": "1"}, manifest={"mcp": []})
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    imported = {"mcp": [{"title": "y", "config": {"url": "http://y"}}]}
    document = {"version": 1, "sections": {"manifest": imported, "env": {"Z": "9"}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["manifest"]})))
    assert data["ok"] is True
    assert set(data["sections"]) == {"manifest"}  # env absent from the report
    assert cm._manifest == imported
    assert cm._env == {"A": "1"}  # env untouched


async def test_import_unknown_section_name_reports_error_not_400(monkeypatch):
    _install(monkeypatch)
    document = {"version": 1, "sections": {"ghost": {"anything": True}}}
    resp = await import_backup(backup_post({"document": document, "sections": ["ghost"]}))
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["ok"] is False
    assert "unknown section" in data["sections"]["ghost"]["errors"][0]


async def test_import_failing_importer_reports_error_and_not_ok(monkeypatch):
    registry = _registry()

    def _boom(_payload):
        raise RuntimeError("importer exploded")

    registry.register_section("boomer", lambda: {"x": 1}, _boom)
    _install(monkeypatch, registry=registry)

    document = {"version": 1, "sections": {"boomer": {"x": 1}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["boomer"]})))
    assert data["ok"] is False
    assert data["sections"]["boomer"]["errors"] == ["importer exploded"]


async def test_import_replays_sections_in_registration_order(monkeypatch):
    # Registration order is a declared DEPENDENCY order, so the caller's list is a SET:
    # how it was typed must not change the stored state or the report.
    registry = _registry()
    replayed: list[str] = []

    def _record(name):
        def _importer(_payload):
            replayed.append(name)
            return _empty_report()

        return _importer

    for name in ("first", "second", "third"):
        registry.register_section(name, dict, _record(name))
    _install(monkeypatch, registry=registry)

    document = {"version": 1, "sections": {"first": {}, "second": {}, "third": {}}}
    data = response_json(
        await import_backup(backup_post({"document": document, "sections": ["third", "first", "second"]}))
    )["data"]
    assert data["ok"] is True
    assert replayed == ["first", "second", "third"]


async def test_import_still_reports_an_unregistered_section_named_out_of_order(monkeypatch):
    # Reordering must not lose a name this host does not register: it still gets its own
    # report entry rather than being dropped by the ordering pass.
    registry = _registry()
    registry.register_section("known", dict, lambda _payload: _empty_report())
    _install(monkeypatch, registry=registry)

    document = {"version": 1, "sections": {"ghost": {}, "known": {}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["ghost", "known"]})))
    assert data["ok"] is False
    assert "unknown section" in data["sections"]["ghost"]["errors"][0]
    assert data["sections"]["known"]["errors"] == []


# -- a plugin-registered section flows through BOTH doors ---------------------


async def test_plugin_section_round_trips_through_both_doors(monkeypatch):
    store: dict = {"value": "seeded"}
    registry = _registry()

    def _exporter():
        return dict(store)

    def _importer(payload):
        store.clear()
        store.update(payload)
        return {"created": 0, "updated": 1, "skipped": 0, "errors": []}

    registry.register_section("demo_plugin", _exporter, _importer)
    _install(monkeypatch, registry=registry)

    # The plugin section appears in the live registry listing.
    names = {s["name"] for s in response_data(await list_sections(_get_req()))}
    assert "demo_plugin" in names

    doc = response_json(await export_backup(backup_post({"sections": ["demo_plugin"]})))
    assert doc["sections"]["demo_plugin"] == {"value": "seeded"}

    store["value"] = "changed"  # wipe/mutate
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["demo_plugin"]})))
    assert data["ok"] is True
    assert data["sections"]["demo_plugin"] == {
        "created": 0,
        "updated": 1,
        "skipped": 0,
        "errors": [],
        "notes": [],
        "details": {},
        "fanout": None,
        "recycle": None,
        "awaiting_respawn": [],
        "roll_deferred": False,
        "roll_deferred_to": None,
        "span_release_error": None,
    }
    assert store == {"value": "seeded"}


@pytest.mark.parametrize(
    ("body", "stored", "report"),
    [
        ({}, "live", {"created": 1, "skipped_existing": 1}),
        ({"mode": "skip"}, "live", {"created": 1, "skipped_existing": 1}),
        ({"mode": "overwrite"}, "archived", {"created": 1, "updated": 1}),
    ],
    ids=["no mode", "skip", "overwrite"],
)
async def test_a_plugin_section_that_reads_the_import_mode_follows_it(monkeypatch, body, stored, report):
    records = {"alpha": "live"}

    async def _importer(payload: dict[str, str]) -> BackupSectionReport:
        result = section_report(BackupSectionReport(details={"skipped_existing": 0}))
        for key, value in payload.items():
            if key not in records:
                result.created += 1
            elif current_import_mode() == "skip":
                result.details["skipped_existing"] += 1
                continue
            else:
                result.updated += 1
            records[key] = value
        return result

    _install(monkeypatch)
    tai42_app.backup.register_section("demo_plugin", lambda: dict(records), _importer)

    document = {"version": 1, "sections": {"demo_plugin": {"alpha": "archived", "beta": "archived"}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["demo_plugin"], **body})))

    assert data == {"ok": True, "sections": {"demo_plugin": _report(**report)}}
    assert records == {"alpha": stored, "beta": "archived"}


# -- env absent, existing-row updates, per-token failure ---------------------


async def test_export_env_absent_returns_empty(monkeypatch):
    cm = _FakeConfigManager(env=None, manifest={"mcp": []})
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    doc = response_json(await export_backup(backup_post({"sections": ["env"]})))
    # No env file yet is a normal empty state — the section exports {}.
    assert doc["sections"]["env"] == {}


async def test_import_env_no_existing_counts_all_created(monkeypatch):
    cm = _FakeConfigManager(env=None)  # read_env raises FileNotFoundError
    _install(monkeypatch, config=SimpleNamespace(config_manager=cm))
    document = {"version": 1, "sections": {"env": {"A": "1", "B": "2"}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["env"]})))
    assert data["ok"] is True
    # With no existing env, every key is a create (none updated).
    section = data["sections"]["env"]
    assert {k: section[k] for k in ("created", "updated", "skipped", "errors")} == {
        "created": 2,
        "updated": 0,
        "skipped": 0,
        "errors": [],
    }
    assert section["fanout"]["mode"] == "local-only"
    assert cm._env == {"A": "1", "B": "2"}


async def test_import_sub_mcp_existing_slug_overwrites(monkeypatch):
    # The slug already exists in the DURABLE store; under overwrite the import replaces it.
    from tai42_contract.sub_mcp import RouteConfig

    from tai42_skeleton.sub_mcp import store as sub_mcp_store

    seeded = sub_mcp_store.InMemorySubMcpStore()
    await seeded.save_route("slug1", RouteConfig(tools=["old"], transport="http"))
    monkeypatch.setattr(sub_mcp_store, "_IN_MEMORY_STORE", seeded)
    router = _FakeSubAppRouter(routes={"slug1": _FakeRouteConfig(["old"], "http")})
    _install(monkeypatch, sub_app=SimpleNamespace(mcp_sub_app_router=router))
    document = {"version": 1, "sections": {"sub_mcp": {"slug1": {"tools": ["new"], "transport": "http"}}}}
    data = response_json(
        await import_backup(backup_post({"document": document, "sections": ["sub_mcp"], "mode": "overwrite"}))
    )["data"]
    assert data["ok"] is True
    assert data["sections"]["sub_mcp"] == _report(updated=1)
    updated = await seeded.get_route("slug1")
    assert updated is not None
    assert updated.tools == ["new"]
    assert router.routes["slug1"].tools == ["new"]


async def test_import_sub_mcp_existing_slug_skipped_by_default(monkeypatch):
    # Under skip (the default) the existing slug is left untouched — its stored config
    # and local binding are not replaced, and it counts as a clean skip.
    from tai42_contract.sub_mcp import RouteConfig

    from tai42_skeleton.sub_mcp import store as sub_mcp_store

    seeded = sub_mcp_store.InMemorySubMcpStore()
    await seeded.save_route("slug1", RouteConfig(tools=["old"], transport="http"))
    monkeypatch.setattr(sub_mcp_store, "_IN_MEMORY_STORE", seeded)
    router = _FakeSubAppRouter(routes={"slug1": _FakeRouteConfig(["old"], "http")})
    _install(monkeypatch, sub_app=SimpleNamespace(mcp_sub_app_router=router))
    document = {"version": 1, "sections": {"sub_mcp": {"slug1": {"tools": ["new"], "transport": "http"}}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["sub_mcp"]})))
    assert data["ok"] is True
    assert data["sections"]["sub_mcp"] == _report(skipped_existing=1)
    kept = await seeded.get_route("slug1")
    assert kept is not None
    assert kept.tools == ["old"]  # untouched
    assert router.routes["slug1"].tools == ["old"]


async def test_import_sub_mcp_malformed_entry_is_skipped_not_fatal(monkeypatch):
    from tai42_skeleton.sub_mcp import store as sub_mcp_store

    monkeypatch.setattr(sub_mcp_store, "_IN_MEMORY_STORE", sub_mcp_store.InMemorySubMcpStore())
    router = _FakeSubAppRouter(routes={})
    _install(monkeypatch, sub_app=SimpleNamespace(mcp_sub_app_router=router))
    # ``bad`` is missing its ``tools`` key (malformed entry); ``bad/slug`` is a
    # well-formed entry whose SLUG is invalid (the service rejects it before its
    # store write); ``good`` is fully valid. Each per-slug failure is recorded, and
    # the restore still processes ``good``.
    document = {
        "version": 1,
        "sections": {
            "sub_mcp": {
                "bad": {"transport": "http"},
                "bad/slug": {"tools": ["t"], "transport": "http"},
                "good": {"tools": ["t"], "transport": "http"},
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["sub_mcp"]})))
    # Per-slug errors make the overall import ``ok=False``, but they do NOT abort the
    # restore — ``good`` is still created and persisted.
    assert data["ok"] is False
    section = data["sections"]["sub_mcp"]
    assert section["created"] == 1
    assert section["skipped"] == 2
    assert any("bad" in err and "malformed" in err for err in section["errors"])
    assert any("bad/slug" in err and "must match" in err for err in section["errors"])
    assert "good" in router.routes
    assert "bad" not in router.routes
    # The invalid slug never reached the durable store.
    assert await sub_mcp_store._IN_MEMORY_STORE.get_route("bad/slug") is None
    assert await sub_mcp_store._IN_MEMORY_STORE.get_route("good") is not None


async def test_import_webhooks_existing_name_overwrites(monkeypatch, execution_gate_off):
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings

    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(
        HookParams(
            owner="deployment",
            name="h1",
            topic="t1",
            target_kind="tool",
            target_name="mytool",
            runs_as=None,
            runs_as_fingerprint=None,
        )
    )
    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: manager)
    _install(monkeypatch)

    document = {
        "version": 1,
        "sections": {
            "webhooks": {
                "hooks": [
                    HookParams(
                        owner="deployment",
                        name="h1",
                        topic="t2",
                        target_kind="tool",
                        target_name="mytool",
                        runs_as=None,
                        runs_as_fingerprint=None,
                    ).model_dump(mode="json")
                ],
                "topic_verifiers": {},
                "trigger_links": [],
                "tombstones": [],
            }
        },
    }
    data = response_json(
        await import_backup(backup_post({"document": document, "sections": ["webhooks"], "mode": "overwrite"}))
    )["data"]
    assert data["ok"] is True
    # ``h1`` already existed and overwrite re-registers it as an update.
    assert data["sections"]["webhooks"] == _report(updated=1)
    assert (await manager.list_hooks())["h1"].topic == "t2"


async def test_import_webhooks_existing_name_skipped_by_default(monkeypatch, execution_gate_off):
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings

    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(
        HookParams(
            owner="deployment",
            name="h1",
            topic="t1",
            target_kind="tool",
            target_name="mytool",
            runs_as=None,
            runs_as_fingerprint=None,
        )
    )
    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: manager)
    _install(monkeypatch)

    document = {
        "version": 1,
        "sections": {
            "webhooks": {
                "hooks": [
                    HookParams(
                        owner="deployment",
                        name="h1",
                        topic="t2",
                        target_kind="tool",
                        target_name="mytool",
                        runs_as=None,
                        runs_as_fingerprint=None,
                    ).model_dump(mode="json")
                ],
                "topic_verifiers": {},
                "trigger_links": [],
                "tombstones": [],
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["webhooks"]})))
    assert data["ok"] is True
    # ``h1`` already existed, so skip leaves it untouched (still on its original topic).
    assert data["sections"]["webhooks"] == _report(skipped_existing=1)
    assert (await manager.list_hooks())["h1"].topic == "t1"


async def test_import_webhooks_keyed_record_with_access_control_off_makes_the_import_report_failure(
    monkeypatch, execution_gate_off
):
    # With access control off a hook naming a key is refused PER RECORD; any per-record error
    # forces ok=false, and the keyless record beside it still imports.
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings

    manager = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: manager)
    _install(monkeypatch)

    document = {
        "version": 1,
        "sections": {
            "webhooks": {
                "hooks": [
                    HookParams(
                        owner="k-fire",
                        name="keyed",
                        topic="t1",
                        target_kind="tool",
                        target_name="mytool",
                        runs_as="k-fire",
                        runs_as_fingerprint="fp-fire",
                    ).model_dump(mode="json"),
                    {
                        "name": "keyless",
                        "topic": "t1",
                        "owner": "deployment",
                        "target_kind": "tool",
                        "target_name": "mytool",
                    },
                ],
                "topic_verifiers": {},
                "trigger_links": [],
                "tombstones": [],
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["webhooks"]})))
    assert data["ok"] is False
    section = data["sections"]["webhooks"]
    assert section["created"] == 1
    assert section["skipped"] == 1
    assert section["errors"] == ["hook 'keyed': runs_as names a key the owner does not hold"]
    assert set(await manager.list_hooks()) == {"keyless"}


async def test_import_webhooks_uncompilable_jq_record_is_per_record_not_a_torn_import(monkeypatch, execution_gate_off):
    # A non-compiling inline jq is refused PER RECORD (reported, ok=false) and the
    # records on EITHER side still import — an abort would leave earlier hooks written.
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings

    manager = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: manager)
    # The hook write renders each inline expression before it compiles it, as the fire does.
    from tai42_skeleton.app import instance

    _install(monkeypatch, storage=instance.app.storage)

    document = {
        "version": 1,
        "sections": {
            "webhooks": {
                "hooks": [
                    HookParams(
                        owner="deployment",
                        name="first",
                        topic="t1",
                        target_kind="tool",
                        target_name="mytool",
                        runs_as=None,
                        runs_as_fingerprint=None,
                    ).model_dump(mode="json"),
                    HookParams(
                        owner="deployment",
                        name="broken",
                        topic="t1",
                        target_kind="tool",
                        target_name="mytool",
                        runs_as=None,
                        runs_as_fingerprint=None,
                        condition=TemplatedText(content=".foo | ("),
                    ).model_dump(mode="json"),
                    HookParams(
                        owner="deployment",
                        name="last",
                        topic="t1",
                        target_kind="tool",
                        target_name="mytool",
                        runs_as=None,
                        runs_as_fingerprint=None,
                    ).model_dump(mode="json"),
                ],
                "topic_verifiers": {},
                "trigger_links": [],
                "tombstones": [],
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["webhooks"]})))
    assert data["ok"] is False
    section = data["sections"]["webhooks"]
    assert section["created"] == 2
    assert section["skipped"] == 1
    assert any("broken" in err and "condition is refused" in err for err in section["errors"])
    assert set(await manager.list_hooks()) == {"first", "last"}


async def test_import_storage_existing_path_overwrites(monkeypatch, records):
    manager = _FakeResourceManager({"greeting.j2": "old"})
    _own_every_object(records, manager)
    _install(monkeypatch, storage=_storage(manager))
    document = {"version": 1, "sections": {"storage": {"greeting.j2": _row(content_text="new", content_type=None)}}}
    data = response_json(
        await import_backup(backup_post({"document": document, "sections": ["storage"], "mode": "overwrite"}))
    )["data"]
    assert data["ok"] is True
    # The path already existed; overwrite replaces its content as an update, and the
    # store mutation drops the compiled cache fleet-wide (fan-out on the report).
    storage_report = data["sections"]["storage"]
    assert storage_report.pop("fanout")["mode"] == "local-only"
    expected = _report(updated=1)
    del expected["fanout"]
    assert storage_report == expected
    assert manager.cleared == 1
    assert manager.texts() == {"greeting.j2": "new"}


async def test_import_storage_existing_path_skipped_by_default(monkeypatch, records):
    manager = _FakeResourceManager({"greeting.j2": "old"})
    _own_every_object(records, manager)
    _install(monkeypatch, storage=_storage(manager))
    document = {"version": 1, "sections": {"storage": {"greeting.j2": _row(content_text="new", content_type=None)}}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["storage"]})))
    assert data["ok"] is True
    # Under skip the existing template is left untouched, counted as a clean skip.
    assert data["sections"]["storage"] == _report(skipped_existing=1)
    assert manager.texts() == {"greeting.j2": "old"}


# -- a storage row lowering a file's sharing: decided after every other section ----------------

_EVERYONE_SHARED = StoredFileOwnership(owner="deployment", visibility="shared", shared_with="*")


@pytest.fixture
def stored_env(monkeypatch) -> Iterator[dict[str, str]]:
    """The settings the hold reads, as stored; no policy or role store; an admin restores."""
    with prompted_settings_registered():
        store = serve_stored_settings(monkeypatch)
        monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: False)
        with bound_caller(monkeypatch, admin=True):
            yield store.env


def _shared_file(monkeypatch, records: MemoryStoredFileOwnership, *, registry=None) -> _FakeResourceManager:
    manager = _FakeResourceManager({"greeting.j2": "live"})
    records.records["greeting.j2"] = _EVERYONE_SHARED
    _install(monkeypatch, registry=registry, storage=_storage(manager))
    return manager


_UNSHARING_DOCUMENT = {
    "version": 1,
    "sections": {"storage": {"greeting.j2": _row(content_text="new", content_type=None)}},
}

_HELD_ROW = (
    "template 'greeting.j2': file greeting.j2 cannot be unshared — held by:\n"
    f"- setting '{PROMPT_ENV}' names 'greeting.j2' at prompt\n"
    "change those configurations first"
)


async def test_a_lowering_storage_row_is_decided_against_what_every_later_section_lands(
    monkeypatch, records, stored_env
):
    async def _names_the_file(_payload: Any) -> dict[str, Any]:
        stored_env[PROMPT_ENV] = json.dumps({"id": "greeting.j2"})
        return {"created": 1}

    registry = _registry()
    registry.register_section("naming", dict, _names_the_file)
    manager = _shared_file(monkeypatch, records, registry=registry)
    document = {"version": 1, "sections": {**_UNSHARING_DOCUMENT["sections"], "naming": {}}}

    data = response_data(
        await import_backup(backup_post({"document": document, "sections": ["storage", "naming"], "mode": "overwrite"}))
    )

    assert data["ok"] is False
    assert data["sections"]["storage"] == {**_report(skipped=1), "errors": [_HELD_ROW]}
    assert manager.texts() == {"greeting.j2": "live"}
    assert records.records["greeting.j2"] == _EVERYONE_SHARED
    assert manager.cleared == 0


async def test_a_stored_setting_holds_a_lowering_storage_row_with_no_configuration_section_selected(
    monkeypatch, records, stored_env
):
    stored_env[PROMPT_ENV] = json.dumps({"id": "greeting.j2"})
    manager = _shared_file(monkeypatch, records)

    data = response_data(
        await import_backup(
            backup_post({"document": _UNSHARING_DOCUMENT, "sections": ["storage"], "mode": "overwrite"})
        )
    )

    assert data["ok"] is False
    assert data["sections"]["storage"]["errors"] == [_HELD_ROW]
    assert manager.texts() == {"greeting.j2": "live"}


@pytest.mark.usefixtures("stored_env")
async def test_a_lowering_storage_row_nothing_names_restores_at_the_end_and_its_eviction_fans_out(monkeypatch, records):
    manager = _shared_file(monkeypatch, records)

    data = response_data(
        await import_backup(
            backup_post({"document": _UNSHARING_DOCUMENT, "sections": ["storage"], "mode": "overwrite"})
        )
    )

    assert data["ok"] is True
    storage_report = data["sections"]["storage"]
    assert storage_report.pop("fanout")["mode"] == "local-only"
    expected = _report(updated=1)
    del expected["fanout"]
    assert storage_report == expected
    assert manager.cleared == 1
    assert manager.texts() == {"greeting.j2": "new"}
    assert records.records["greeting.j2"] == StoredFileOwnership(owner="deployment")


async def test_a_deferred_part_that_raises_is_its_section_s_error_and_its_first_part_stands(monkeypatch):
    async def _fails(_report: Any) -> None:
        raise RuntimeError("the deferred part failed")

    async def _first_part(_payload: Any) -> dict[str, Any]:
        defer_to_import_end("parted", _fails)
        return {"created": 2}

    registry = BackupRegistry()
    registry.register_section("parted", dict, _first_part)
    _install(monkeypatch, registry=registry)
    document = {"version": 1, "sections": {"parted": {}}}

    data = response_data(await import_backup(backup_post({"document": document, "sections": ["parted"]})))

    assert data["ok"] is False
    assert data["sections"]["parted"]["created"] == 2
    assert data["sections"]["parted"]["errors"] == ["the deferred part failed"]


async def test_import_access_control_scope_failure_is_per_token_skip(monkeypatch):

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    install_access_control_stores(monkeypatch, FakeAccessControlPg(), FakeRedis())
    _install(monkeypatch)

    # A token referencing a scope that was never provisioned: ``add_user_api_key``
    # raises ValueError, surfaced as a loud per-token skip — the section stays not-ok
    # and no key is minted.
    document = {
        "version": 1,
        "sections": {
            "access_control": {
                "scopes": {},
                "patterns": {},
                "tokens": [{"user_id": "u1", "description": "d", "scopes": ["ghost-scope"]}],
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    assert data["ok"] is False
    report = data["sections"]["access_control"]
    assert report["skipped"] == 1
    assert report["created"] == 0
    assert report["details"]["new_api_keys"] == []
    assert any("u1" in err for err in report["errors"])


async def test_import_access_control_existing_token_is_clean_skip(monkeypatch):
    # A live key (identity record AND policy row present) is a CLEAN skip
    # (``skipped_existing``), never a re-mint and never an error — the live key stands.

    from tai42_skeleton.access_control import api_key_lifecycle

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    pg = FakeAccessControlPg()
    redis = FakeRedis()
    install_access_control_stores(monkeypatch, pg, redis)
    # Provision a genuine live key: both storage homes populated.
    pg.add_principal("owner1")
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id="owner1")
    fingerprint = pg.policy_body("u1")["policy_data"][KEY_FINGERPRINT_CLAIM]
    _install(monkeypatch)

    document = {
        "version": 1,
        "sections": {
            "access_control": {
                "scopes": {},
                "patterns": {},
                "tokens": [{"user_id": "u1", "description": "d", "scopes": []}],
            }
        },
    }
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["access_control"]})))
    assert data["ok"] is True  # a clean skip is not an error
    report = data["sections"]["access_control"]
    assert report["details"]["skipped_existing"] == 1
    assert report["skipped"] == 0
    assert report["created"] == 0
    assert report["errors"] == []
    assert report["details"]["new_api_keys"] == []
    # The live key's fingerprint is untouched — nothing was re-minted.
    assert pg.policy_body("u1")["policy_data"][KEY_FINGERPRINT_CLAIM] == fingerprint


async def test_import_access_control_existing_token_not_reminted_under_overwrite(monkeypatch):
    # A live key is skip-only under EVERY mode: even with mode "overwrite" an already
    # provisioned user id is a CLEAN skip, never a re-mint. Unlike the scope/route/hook
    # branches, the token branch does not consult mode — the live key stands.

    from tai42_skeleton.access_control import api_key_lifecycle

    from ..access_control.conftest import FakeAccessControlPg, FakeRedis

    pg = FakeAccessControlPg()
    redis = FakeRedis()
    install_access_control_stores(monkeypatch, pg, redis)
    # Provision a genuine live key: both storage homes populated.
    pg.add_principal("owner1")
    await api_key_lifecycle.add_user_api_key("u1", "d", ["*"], owner_user_id="owner1")
    fingerprint = pg.policy_body("u1")["policy_data"][KEY_FINGERPRINT_CLAIM]
    _install(monkeypatch)

    document = {
        "version": 1,
        "sections": {
            "access_control": {
                "scopes": {},
                "patterns": {},
                "tokens": [{"user_id": "u1", "description": "d", "scopes": []}],
            }
        },
    }
    data = response_data(
        await import_backup(backup_post({"document": document, "sections": ["access_control"], "mode": "overwrite"}))
    )
    assert data["ok"] is True  # a clean skip is not an error, even under overwrite
    report = data["sections"]["access_control"]
    assert report["details"]["skipped_existing"] >= 1
    assert report["created"] == 0
    assert report["errors"] == []
    assert report["details"]["new_api_keys"] == []
    # Overwrite mode does NOT re-mint the token: the live key's fingerprint is unchanged.
    assert pg.policy_body("u1")["policy_data"][KEY_FINGERPRINT_CLAIM] == fingerprint


async def test_versioned_documents_section_round_trips_through_router(monkeypatch):
    seed_versioned_documents(serve_fake_versioning_backup_pg(monkeypatch))
    _install(monkeypatch)

    # Export the whole kind-agnostic store through the section exporter.
    doc = response_json(await export_backup(backup_post({"sections": ["versioned_documents"]})))
    section = doc["sections"]["versioned_documents"]
    assert {d["name"] for d in section["documents"]} == {"wv", "guard"}
    assert len(section["versions"]) == 6

    # Restore the exported payload into a fresh store through the section importer.
    target = serve_fake_versioning_backup_pg(monkeypatch)
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["versioned_documents"]})))
    assert data["ok"] is True
    assert data["sections"]["versioned_documents"]["created"] == 3
    assert {d["name"] for d in target.documents} == {"wv", "guard"}


# -- the archive of the published files --------------------------------------

_ARCHIVE_PATH = "/api/backup/publication-files"
_PUBLISHED = {"publications/s/p/index.html": b"<h1>hi</h1>", "publications/s/q.tar": bytes(range(256)) * 20}


def _archive_post(archive: bytes, query: str = "") -> Request:
    return http_request("POST", _ARCHIVE_PATH, body=archive, query=query, after_body="disconnect")


async def _exported_archive(monkeypatch) -> bytes:
    install_app_storage(monkeypatch, InMemoryBytesStorage(_PUBLISHED))
    return await sent_body(await export_publication_files_archive(_get_req()))


async def test_the_published_files_travel_through_the_two_archive_doors(monkeypatch):
    install_app_storage(monkeypatch, InMemoryBytesStorage(_PUBLISHED))
    sent = await export_publication_files_archive(_get_req())
    assert (sent.status_code, sent.media_type) == (200, "application/x-tar")
    assert sent.headers["content-disposition"].startswith('attachment; filename="tai-publication-files-')
    archive = await sent_body(sent)

    target = InMemoryBytesStorage()
    install_app_storage(monkeypatch, target)
    response = await import_publication_files_archive(_archive_post(archive))

    assert response.status_code == 200
    assert response_data(response) == {"written": 2, "skipped": 0, "refused": []}
    assert target.items == _PUBLISHED


@pytest.mark.parametrize(
    ("query", "report", "stored"),
    [
        ("", {"written": 1, "skipped": 1, "refused": []}, b"standing"),
        ("mode=skip", {"written": 1, "skipped": 1, "refused": []}, b"standing"),
        ("mode=overwrite", {"written": 2, "skipped": 0, "refused": []}, b"<h1>hi</h1>"),
    ],
)
async def test_the_archive_s_import_follows_the_mode_of_its_query(monkeypatch, query, report, stored):
    archive = await _exported_archive(monkeypatch)
    target = InMemoryBytesStorage({"publications/s/p/index.html": b"standing"})
    install_app_storage(monkeypatch, target)

    response = await import_publication_files_archive(_archive_post(archive, query))

    assert response_data(response) == report
    assert target.items["publications/s/p/index.html"] == stored


async def test_the_archive_s_import_refuses_a_mode_it_does_not_have(monkeypatch):
    target = InMemoryBytesStorage()
    install_app_storage(monkeypatch, target)

    response = await import_publication_files_archive(_archive_post(b"", "mode=merge"))

    assert response.status_code == 422
    assert [field["loc"] for field in response_json(response)["fields"]] == [["mode"]]


async def test_the_archive_s_import_refuses_a_body_that_is_no_archive(monkeypatch):
    install_app_storage(monkeypatch, InMemoryBytesStorage())

    response = await import_publication_files_archive(_archive_post(b"no tar"))

    assert response.status_code == 400
    assert response_error(response).startswith("the body is not a whole tar archive: ")


async def test_the_archive_doors_without_a_storage_provider_answer_501(monkeypatch):
    install_app_storage(monkeypatch, None)

    for response in (
        await export_publication_files_archive(_get_req()),
        await import_publication_files_archive(_archive_post(b"")),
    ):
        assert response.status_code == 501
        assert response_error(response) == "storage needs a storage-provider plugin"


async def test_an_archive_past_its_own_bound_is_refused_naming_the_setting():
    limit = backup_settings().max_archive_bytes
    body_limit._reset_body_limit_route_matchers_cache()
    request = http_request("POST", _ARCHIVE_PATH, headers={"content-length": str(limit + 1)})
    sent: list[Any] = []

    async def never_reached(*_asgi: object) -> None:
        raise AssertionError("the archive past the bound reached the route")

    async def send(message: Any) -> None:
        sent.append(message)

    await BodyLimitMiddleware(never_reached)(request.scope, request.receive, send)

    assert sent[0]["status"] == 413
    assert json.loads(sent[1]["body"]) == {"error": f"the archive exceeds TAI_BACKUP_MAX_ARCHIVE_BYTES ({limit})"}
