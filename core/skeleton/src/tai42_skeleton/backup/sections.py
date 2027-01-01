"""The host's own backup sections — the skeleton as first consumer of its ``app.backup`` facet.

Each section here is a thin exporter/importer pair over the owning subsystem's existing
read/write seam; a section with restore checks of its own has its own module, and
:func:`register_core_sections` registers every one in replay order. Exporters/importers reach
the live subsystems through ``tai42_app`` at CALL time, so a section is a closure
over the running app, not a snapshot taken at registration.

An exporter returns a JSON-safe payload; an importer returns a
:class:`BackupSectionReport`. The platform reads only its typed fields
(``created``/``updated``/``skipped``/``errors`` plus the ``fanout`` ``manifest`` and
``env`` fill with the per-worker fleet report of their reload broadcast); each
section's own counts (the ``skipped_existing`` tally, ``access_control``'s minted
``new_api_keys``) ride the open ``details`` map. A section whose backing subsystem is
absent lets the seam raise; the router catches it per-section — these functions never
swallow it. The ``manifest`` and ``env`` sections also fill ``recycle`` and ``awaiting_respawn``
with the fleet recycle roll their change ran. A change of theirs that landed but whose fleet
propagation failed is reported, not raised: its counts, its failure as the section's error, and
the fleet report and roll it still ran, so the roll is never lost to a zero-count report.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from tai42_contract.app import tai42_app
from tai42_contract.app.responses import FanoutSummary, RecycleRoll
from tai42_contract.backup import BackupSectionReport
from tai42_kit.backup.import_mode import current_import_mode

from tai42_skeleton.backup.jq_library_section import register_jq_library_backup_section
from tai42_skeleton.backup.registry import _empty_report
from tai42_skeleton.backup.schedules_section import register_schedules_backup_section
from tai42_skeleton.backup.storage_section import register_storage_backup_section
from tai42_skeleton.backup.webhooks_section import _export_webhooks, _import_webhooks
from tai42_skeleton.states.backup import register_states_backup_section

if TYPE_CHECKING:
    from tai42_skeleton.config.service import ApplyResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

logger = logging.getLogger(__name__)

# -- manifest ----------------------------------------------------------------


def _export_manifest() -> dict[str, Any]:
    # Preserved-tag view: each ``!ENV`` reference travels as its literal marker
    # string, not the resolved secret, so this non-secret section carries no live secret.
    return tai42_app.config.config_manager.read_manifest_preserved()


async def _import_manifest(payload: dict[str, Any]) -> BackupSectionReport:
    # Import cycle: config.service -> results -> _broadcast -> app.instance -> app.server -> serving_core -> here.
    from tai42_skeleton.config.service import ConfigService
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    # Replaces the persisted manifest as a whole through the pipeline (validate on the
    # resolved projection, build, persist, broadcast). A refusal of either raises here
    # with nothing persisted; the router records it as this section's error.
    try:
        result = await ConfigService.from_app().apply_replace(payload)
    except FleetBroadcastError as exc:
        return _landed_change_report("manifest", exc, updated=1)
    return _applied_change_report(result, updated=1)


# -- env ---------------------------------------------------------------------


def _export_env() -> dict[str, str]:
    try:
        return tai42_app.config.config_manager.read_env()
    except FileNotFoundError:
        # No env file yet is a normal empty state, not an error.
        return {}


async def _import_env(payload: dict[str, str]) -> BackupSectionReport:
    from tai42_skeleton.config.service import ConfigService
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    config_manager = tai42_app.config.config_manager
    try:
        existing = config_manager.read_env()
    except FileNotFoundError:
        existing = {}
    created = sum(1 for key in payload if key not in existing)
    updated = sum(1 for key in payload if key in existing)
    # Apply through the pipeline: validated, built, persisted, broadcast to the fleet.
    try:
        result = await ConfigService.from_app().apply_env_change(payload)
    except FleetBroadcastError as exc:
        return _landed_change_report("env", exc, created=created, updated=updated)
    return _applied_change_report(result, created=created, updated=updated)


# -- the config sections' reports ---------------------------------------------


def _applied_change_report(result: ApplyResult, *, created: int = 0, updated: int = 0) -> BackupSectionReport:
    """The report of a config section whose change applied: its counts, fan-out, roll and span release."""
    from tai42_skeleton.operations._broadcast import result_recycle_roll

    roll = result_recycle_roll(result)
    return BackupSectionReport(
        created=created,
        updated=updated,
        fanout=FanoutSummary.model_validate(result.fanout),
        recycle=None if roll is None else RecycleRoll.model_validate(roll),
        awaiting_respawn=list(result.awaiting_respawn),
        roll_deferred=result.roll_deferred,
        roll_deferred_to=result.roll_deferred_to,
        span_release_error=result.span_release_error,
    )


def _landed_change_report(
    section: str, exc: FleetBroadcastError, *, created: int = 0, updated: int = 0
) -> BackupSectionReport:
    """The report of a config section whose change landed but whose propagation failed (``exc``).

    The change is persisted, so its counts stand; the failure is the section's error (WARNING-logged
    with its traceback), next to the fleet report, the recycle roll the change still ran and the
    workers awaiting a respawn after it, and the span release.
    """
    from tai42_skeleton.operations._broadcast import fleet_fanout, roll_outcome_body

    logger.warning("backup import of section %r: %s", section, exc, exc_info=exc)
    return BackupSectionReport(
        created=created,
        updated=updated,
        errors=[str(exc)],
        fanout=FanoutSummary.model_validate(fleet_fanout(exc.report)),
        **roll_outcome_body(exc.roll),
        span_release_error=exc.span_release_error,
    )


# -- access_control ----------------------------------------------------------


async def _export_access_control() -> dict[str, Any]:
    from tai42_skeleton.access_control.backup import export_access_control

    return await export_access_control()


async def _import_access_control(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.access_control.backup import import_access_control

    return await import_access_control(payload, current_import_mode())


# -- person_limits -----------------------------------------------------------


async def _export_person_limits() -> dict[str, dict[str, Any]]:
    from tai42_skeleton.operations.limits.backup import export_person_limits

    return await export_person_limits()


async def _import_person_limits(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.operations.limits.backup import import_person_limits

    return await import_person_limits(payload, current_import_mode())


# -- media_formats -----------------------------------------------------------


async def _export_media_formats() -> list[dict[str, Any]]:
    from tai42_skeleton.media_formats.backup import export_media_formats

    return await export_media_formats()


async def _import_media_formats(payload: list[Any]) -> BackupSectionReport:
    from tai42_skeleton.media_formats.backup import import_media_formats

    return await import_media_formats(payload, current_import_mode())


# -- sub_mcp -----------------------------------------------------------------


async def _export_sub_mcp() -> dict[str, Any]:
    # From the durable store (source of truth), not this worker's in-process cache.
    from tai42_skeleton.sub_mcp.store import get_sub_mcp_store

    routes = await get_sub_mcp_store().list_routes()
    return {slug: config.model_dump() for slug, config in routes.items()}


async def _import_sub_mcp(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.sub_mcp import service
    from tai42_skeleton.sub_mcp.store import get_sub_mcp_store

    store = get_sub_mcp_store()
    mode = current_import_mode()
    report = _empty_report()
    for slug, config in payload.items():
        # Counts reflect DURABLE state (store presence), not this worker's local cache.
        existed = await store.get_route(slug) is not None
        if existed and mode == "skip":
            # Existing route (keyed by slug) left untouched — stored config and local binding intact.
            report.details["skipped_existing"] += 1
            continue
        if not isinstance(config, dict) or "tools" not in config:
            # Malformed entry is a loud per-slug rejection, never an aborted restore.
            report.errors.append(
                f"sub-MCP app {slug!r}: malformed backup entry (expected a mapping with a 'tools' key)"
            )
            report.skipped += 1
            continue
        try:
            # The service validates slug shape + transport BEFORE its store write, so a
            # malformed slug is a per-slug rejection, never a phantom route or garbage row.
            await service.register_sub_mcp_app(slug, config["tools"], config.get("transport", "http"))
        except ValueError as exc:
            report.errors.append(f"sub-MCP app {slug!r}: {exc}")
            report.skipped += 1
            continue
        if existed:
            report.updated += 1
        else:
            report.created += 1
    return report


# -- conversations -----------------------------------------------------------


async def _export_conversations() -> dict[str, Any]:
    from tai42_skeleton.conversations.backup import export_conversation_routes

    return await export_conversation_routes()


async def _import_conversations(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.conversations.backup import import_conversation_routes

    return await import_conversation_routes(payload, current_import_mode())


# -- conversation target config ----------------------------------------------


async def _export_conversation_target_config() -> dict[str, Any]:
    from tai42_skeleton.conversations.target_config_backup import export_target_configs

    return await export_target_configs()


async def _import_conversation_target_config(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.conversations.target_config_backup import import_target_configs

    return await import_target_configs(payload, current_import_mode())


# -- sandbox_profiles --------------------------------------------------------


async def _export_sandbox_profiles() -> dict[str, Any]:
    from tai42_skeleton.sandbox_profiles.backup import export_sandbox_profiles

    return await export_sandbox_profiles()


async def _import_sandbox_profiles(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.sandbox_profiles.backup import import_sandbox_profiles

    return await import_sandbox_profiles(payload, current_import_mode())


# -- connector_categories / connectors / connector_connections / connector_oauth_clients ----


async def _export_connector_categories() -> dict[str, Any]:
    from tai42_skeleton.connectors.store.backup import export_connector_categories

    return await export_connector_categories()


async def _import_connector_categories(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.connectors.store.backup import import_connector_categories

    return await import_connector_categories(payload, current_import_mode())


async def _export_variables() -> list[dict[str, Any]]:
    from tai42_skeleton.variables.backup import export_variables

    return await export_variables()


async def _import_variables(payload: list[Any]) -> BackupSectionReport:
    from tai42_skeleton.variables.backup import import_variables

    return await import_variables(payload, current_import_mode())


async def _export_connectors() -> dict[str, Any]:
    from tai42_skeleton.connectors.custom.backup import export_connectors

    return await export_connectors()


async def _import_connectors(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.connectors.custom.backup import import_connectors

    return await import_connectors(payload, current_import_mode())


async def _export_connector_connections() -> list[dict[str, Any]]:
    from tai42_skeleton.connectors.store.backup import export_connector_connections

    return await export_connector_connections()


async def _import_connector_connections(payload: list[dict[str, Any]]) -> BackupSectionReport:
    from tai42_skeleton.connectors.store.backup import import_connector_connections

    return await import_connector_connections(payload, current_import_mode())


async def _export_connector_oauth_clients() -> list[dict[str, Any]]:
    from tai42_skeleton.connectors.store.backup import export_connector_oauth_clients

    return await export_connector_oauth_clients()


async def _import_connector_oauth_clients(payload: list[dict[str, Any]]) -> BackupSectionReport:
    from tai42_skeleton.connectors.store.backup import import_connector_oauth_clients

    return await import_connector_oauth_clients(payload, current_import_mode())


# -- versioned_documents (the kind-agnostic versioned-document store) ---------


async def _export_versioned_documents() -> dict[str, Any]:
    from tai42_skeleton.versioning.backup import export_versioned_documents

    return await export_versioned_documents()


async def _import_versioned_documents(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.versioning.backup import import_versioned_documents

    return await import_versioned_documents(payload, current_import_mode())


# -- publication_settings ----------------------------------------------------


async def _export_publication_settings() -> dict[str, dict[str, Any]]:
    from tai42_skeleton.publications.backup import export_publication_settings

    return await export_publication_settings()


async def _import_publication_settings(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.publications.backup import import_publication_settings

    return await import_publication_settings(payload, current_import_mode())


# -- tool_meta (the folder tree + per-tool organizational overlay) ------------


async def _export_tool_meta() -> dict[str, Any]:
    from tai42_skeleton.tool_meta.backup import export_tool_meta

    return await export_tool_meta()


async def _import_tool_meta(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.tool_meta.backup import import_tool_meta

    return await import_tool_meta(payload, current_import_mode())


# -- registration ------------------------------------------------------------


def register_core_sections(registry: Any) -> None:
    """Register the skeleton's built-in sections on ``registry``.

    Called once per app-object construction, so an in-place reload (same app object)
    never re-registers. Registration order IS an import's replay order: a section
    deciding its records against live state another section restores is registered AFTER it.
    """
    # The env first: the manifest's ``!ENV`` markers and the settings its modules read (the storage
    # provider's among them) come from it.
    registry.register_section("env", _export_env, _import_env, secret=True)
    # The manifest before ``storage``: its reload registers the storage provider the files are written into.
    registry.register_section("manifest", _export_manifest, _import_manifest)
    # Before every section whose records name a stored resource by id (access control, states, the
    # agents' and presets' documents, webhooks, conversations, schedules): they are checked against
    # the objects this section restores. Its rows lowering a file's sharing run at the import's
    # end, against the configurations those sections leave.
    register_storage_backup_section(registry)
    # The jq library's files, one checked write: after ``storage``, before ``states``, whose templates' programs call
    # the library's defs.
    register_jq_library_backup_section(registry)
    registry.register_section("access_control", _export_access_control, _import_access_control, secret=True)
    # A person's override by the person's key: a principal ``access_control`` restores, or a member the
    # accounts provider's own section restores after every core section; the row is read once the person exists.
    registry.register_section("person_limits", _export_person_limits, _import_person_limits)
    # The conversions by their owner's key, as a person's override is. A conversion holds its tool by name, whether
    # the tool stands or not.
    registry.register_section("media_formats", _export_media_formats, _import_media_formats)
    # The variables before the connectors, whose definitions name them. secret=True: a plain one's value
    # travels in clear.
    registry.register_section("variables", _export_variables, _import_variables, secret=True)
    # The sandbox profiles before the records that name one: the connectors, and the agents' templates of
    # ``versioned_documents``.
    registry.register_section("sandbox_profiles", _export_sandbox_profiles, _import_sandbox_profiles)
    # The connectors before every section whose records name a tool of theirs or a connection: a connector names
    # its category, and a connection, like a stored client, its connector.
    registry.register_section("connector_categories", _export_connector_categories, _import_connector_categories)
    registry.register_section("connectors", _export_connectors, _import_connectors)
    registry.register_section(
        "connector_connections", _export_connector_connections, _import_connector_connections, secret=True
    )
    registry.register_section(
        "connector_oauth_clients", _export_connector_oauth_clients, _import_connector_oauth_clients, secret=True
    )
    registry.register_section("sub_mcp", _export_sub_mcp, _import_sub_mcp)
    # States before every section that restores a binding: a restored binding attaches templates
    # on states, so the declarations and stored templates it names restore first.
    register_states_backup_section(registry)
    # The agents and presets before every section whose records name one: a hook's or a schedule's agent
    # target is checked against the templates stored, a route against its preset's stored body where the
    # preset is live. After ``states``, whose attachments a preset's binding is judged against, and after
    # ``sandbox_profiles``, which an agent's template names. Body-opaque and kind-agnostic, so ONE section
    # covers every kind. secret=True: the ``settings_profile`` kind stores env values verbatim, secrets included.
    registry.register_section(
        "versioned_documents", _export_versioned_documents, _import_versioned_documents, secret=True
    )
    # A publication's settings after its document, whose id a row is keyed by here.
    registry.register_section("publication_settings", _export_publication_settings, _import_publication_settings)
    # AFTER ``access_control`` and ``storage`` (records decided against the live policy
    # store, which those restore) and ``versioned_documents`` (the agents its hooks target).
    # secret=True: the bulk export aggregates hook ``tool_kwargs`` and full token hashes,
    # broader than the grantable per-record read.
    registry.register_section("webhooks", _export_webhooks, _import_webhooks, secret=True)
    # AFTER ``access_control``/``storage``, as ``webhooks``. secret=False: export equals the
    # grantable route-list read (``callback_secret`` excluded, re-minted only on overwrite).
    registry.register_section("conversations", _export_conversations, _import_conversations)
    # The per-target conversation config (multichannel opt-in + first-contact greeting).
    # Non-secret operator config — the connectors split's non-secret half — registered
    # beside the routing rows it configures.
    registry.register_section(
        "conversation_target_config",
        _export_conversation_target_config,
        _import_conversation_target_config,
    )
    register_schedules_backup_section(registry)
    # Tool-metadata overlay (folders + per-tool rows). Not secret-bearing.
    registry.register_section("tool_meta", _export_tool_meta, _import_tool_meta)
