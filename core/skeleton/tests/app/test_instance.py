"""The process app singleton: ``instance.app`` is a built ``TaiMCP`` whose
``lifespan`` context opens (and, on exit, closes) the sub-app router lifespan.
Process-wide resource teardown lives on ``app_context`` (see ``test_lifecycle``),
not here.
"""

from __future__ import annotations

import inspect
import logging
from contextlib import asynccontextmanager
from functools import partial

import pytest
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.app.instance as instance
from tai42_skeleton.app import build
from tai42_skeleton.app.build import build_app
from tai42_skeleton.app.server import TaiMCP


def test_app_singleton_is_taimcp():
    assert isinstance(instance.app, TaiMCP)
    assert instance.app.fastmcp.name == "Tai"


def test_reading_the_running_app_while_none_is_built_is_refused_and_builds_none(monkeypatch):
    # Only an entry point builds the app: a read before it says so instead of building one on the side.
    monkeypatch.setattr(instance, "_app", None)
    with pytest.raises(RuntimeError, match="no process app is built"):
        instance.running_app()
    with pytest.raises(RuntimeError, match="no process app is built"):
        _ = instance.app
    assert instance.built_app() is None


def test_build_app_is_idempotent():
    assert build_app() is build_app()
    assert build_app() is instance.app


def test_rehydrate_presets_wired_as_startup_and_reload():
    # Versioned presets rehydrate at boot AND on every in-place reload, so a
    # persisted preset survives a restart and a reload_config().
    assert build.rehydrate_versioned_presets_if_store_in_use in instance.app._startup_handlers.values()
    assert build.rehydrate_versioned_presets_if_store_in_use in instance.app._reload_handlers.values()


def test_platform_tool_referees_wired_as_startup_and_reload():
    # Each start clears the referee registries, so the platform's own referees are armed on every one.
    from tai42_skeleton.app.tool_referees import register_platform_tool_referees

    assert register_platform_tool_referees in instance.app._startup_handlers.values()
    assert register_platform_tool_referees in instance.app._reload_handlers.values()


def test_the_route_connection_referee_and_the_connect_ask_binding_are_armed_at_startup_and_reload():
    # Each start clears the referees and the connect-ask steps, so both are armed on every one.
    from tai42_skeleton.channels.connect_ask_binding import register_connect_ask_binding
    from tai42_skeleton.conversations.route_connection_referee import register_route_connection_referee

    for register in (register_route_connection_referee, register_connect_ask_binding):
        assert register in instance.app._startup_handlers.values()
        assert register in instance.app._reload_handlers.values()


def test_the_media_claiming_kinds_register_at_startup_and_reload(monkeypatch):
    # A read, a claim and the reaper ask a claim's kind through its registered reader, so every epoch registers them.
    from tai42_skeleton.app.media_claiming_kinds import file_names_result, register_platform_claiming_kinds
    from tai42_skeleton.conversations.media_meta import CONVERSION_MEDIA_KIND
    from tai42_skeleton.conversations.settings import conversations_settings
    from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND, record_names_media
    from tai42_skeleton.interactions import media_claims
    from tai42_skeleton.interactions.ask.question_media import stored_question_media
    from tai42_skeleton.operations.hooks import hook_names_media
    from tai42_skeleton.operations.schedules import schedule_names_media
    from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND, input_names_media

    assert register_platform_claiming_kinds in instance.app._startup_handlers.values()
    assert register_platform_claiming_kinds in instance.app._reload_handlers.values()
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    readers = {
        INPUT_MEDIA_KIND: input_names_media,
        "schedule": schedule_names_media,
        "hook": hook_names_media,
        CONVERSION_MEDIA_KIND: file_names_result,
    }
    record_reader = media_claims._KINDS[ROUTE_RECORD_MEDIA_KIND].names_media
    assert isinstance(record_reader, partial)
    assert (record_reader.func, record_reader.args, record_reader.keywords) == (
        record_names_media,
        (stored_question_media,),
        {},
    )
    assert {
        **{
            name: media_claims.ClaimingKind(name=name, names_media=reader, retention_seconds=None)
            for name, reader in readers.items()
        },
        ROUTE_RECORD_MEDIA_KIND: media_claims.ClaimingKind(
            name=ROUTE_RECORD_MEDIA_KIND,
            names_media=record_reader,
            retention_seconds=conversations_settings().answer_retention_ttl_seconds,
        ),
    } == media_claims._KINDS


def test_the_conversion_place_kinds_register_at_startup_and_reload():
    # A place is read and saved through its registered kind, so every epoch registers them.
    from tai42_skeleton.app.conversion_place_kinds import register_platform_conversion_place_kinds

    assert register_platform_conversion_place_kinds in instance.app._startup_handlers.values()
    assert register_platform_conversion_place_kinds in instance.app._reload_handlers.values()


def _unwrapped(handlers) -> list:
    """The handlers as registered, each access-control handler seen through its gate."""
    return [getattr(handler, "__wrapped__", handler) for handler in handlers]


def test_access_control_probe_wired_as_startup():
    # The active identity provider's healthcheck is registered as a startup handler,
    # run while the gate is enabled: it is THE boot probe. Dropping it silently
    # re-opens the boot trap (a broken backend boots clean and dies on the first
    # authenticated request), so this pins the wiring, not just the probe function.
    from tai42_skeleton.access_control.startup import probe_identity_provider

    assert probe_identity_provider in _unwrapped(instance.app._startup_handlers.values())


def test_fenced_route_audit_wired_as_startup_and_reload():
    # A reload can mount a new fenced route, so the fence-resolvability audit must run
    # on reload as well as at boot — otherwise a reload-added fenced route fails open
    # until restart. Both registrations are pinned.
    from tai42_skeleton.access_control.startup import check_fenced_routes_resolvable

    assert check_fenced_routes_resolvable in _unwrapped(instance.app._startup_handlers.values())
    assert check_fenced_routes_resolvable in _unwrapped(instance.app._reload_handlers.values())


def test_route_row_audit_wired_as_startup():
    # A route row stored in a form no request path reduces to must fail the boot, so the
    # canonical-row audit is a startup handler of the access-control build.
    from tai42_skeleton.access_control.startup import check_route_rows_canonical

    assert check_route_rows_canonical in _unwrapped(instance.app._startup_handlers.values())


@pytest.mark.parametrize("enable", ["true", "false"])
def test_an_access_control_handler_runs_only_while_the_gate_is_enabled(monkeypatch, enable):
    # The gate's setting is read as the handler runs, so the env the epoch builds under
    # decides it; a sync handler stays sync and keeps its registry key.
    calls: list[str] = []

    def check_something() -> None:
        calls.append("ran")

    gated = build._when_access_control_enabled(check_something)
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", enable)
    reset_all_settings()
    try:
        assert gated() is None
    finally:
        monkeypatch.delenv("ACCESS_CONTROL_ENABLE")
        reset_all_settings()

    assert calls == (["ran"] if enable == "true" else [])
    assert (gated.__module__, gated.__qualname__) == (check_something.__module__, check_something.__qualname__)
    assert not inspect.iscoroutinefunction(gated)


def test_mount_change_listener_invalidates_the_policy_cache():
    # A sub-MCP mount change reaches the access-control policy cache only through the
    # listener the composition root wires on the sub-MCP write chokepoint.
    from tai42_skeleton.sub_mcp import service

    build_app()
    assert service._mount_change_listeners.count(build._invalidate_policy_cache) == 1


async def test_invalidate_policy_cache_bumps_the_policy_version(monkeypatch):
    from tai42_skeleton.access_control import policy_version

    bumps: list[int] = []

    async def _bump() -> int:
        bumps.append(1)
        return len(bumps)

    monkeypatch.setattr(policy_version, "bump_policy_version", _bump)
    await build._invalidate_policy_cache()
    assert bumps == [1]


# --- versioned-preset rehydration gate --------------------------------------


def _clear_database_env(monkeypatch) -> None:
    # Every skeleton store gates on the one bound-database password; clearing it (and
    # any connector redis env) leaves the DB-backed features cleanly OFF.
    import os

    for key in list(os.environ):
        if key.startswith(("CONNECTORS_", "CONNECTOR_STORE_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)


def _record_rehydrate(monkeypatch) -> list[bool]:
    calls: list[bool] = []

    async def fake_rehydrate() -> None:
        calls.append(True)

    monkeypatch.setattr(build_app().preset_manager, "rehydrate", fake_rehydrate)
    return calls


async def test_rehydrate_skipped_when_versioning_store_unused(monkeypatch):
    # Skeleton database unconfigured: the handler skips the load (no Postgres at boot).
    _clear_database_env(monkeypatch)
    calls = _record_rehydrate(monkeypatch)

    await build.rehydrate_versioned_presets_if_store_in_use()

    assert calls == []


async def test_rehydrate_runs_when_versioning_store_env_present(monkeypatch):
    _clear_database_env(monkeypatch)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    calls = _record_rehydrate(monkeypatch)

    await build.rehydrate_versioned_presets_if_store_in_use()

    assert calls == [True]


# --- logging reload handler -------------------------------------------------


def test_apply_logging_wired_only_by_cli_seam_registration(monkeypatch):
    # A bare ``build_app()`` does NOT register the root-logger re-apply nor fastmcp's settings
    # re-read — an embedded app never reconfigures the host's logging or the host's fastmcp
    # settings. The CLI seams register them explicitly
    # via ``register_cli_process_state``: the first after the boot env bridge and on reload, the
    # second on every settings reset, never as a startup handler. The singleton and the hooks are
    # reset first so a prior CLI-seam registration in this process (e.g. from the backend beat
    # test) cannot spuriously FAIL the absence assertion by collection-order luck.
    from tai42_kit.settings import cache_registry

    monkeypatch.setattr(instance, "_app", None)
    monkeypatch.setattr(cache_registry, "_RESET_HOOKS", {})

    app = build_app()
    assert build.apply_logging_settings not in app._reload_handlers.values()
    assert build.apply_logging_settings not in app._boot_env_handlers.values()
    assert build.apply_logging_settings not in app._startup_handlers.values()
    assert build.follow_applied_env not in cache_registry._RESET_HOOKS.values()

    build.register_cli_process_state()
    assert build.apply_logging_settings in app._reload_handlers.values()
    assert build.apply_logging_settings in app._boot_env_handlers.values()
    assert build.apply_logging_settings not in app._startup_handlers.values()
    # The step every env apply ends with, before a generation's server is built.
    assert build.follow_applied_env in cache_registry._RESET_HOOKS.values()


def test_build_app_registers_the_connector_log_rule_again_on_every_settings_reset(monkeypatch):
    # The rule masks the connector-meta token key the applied env names, so the build
    # registers it again on every settings reset, the step every env apply ends with.
    from tai42_kit.settings import cache_registry

    monkeypatch.setattr(instance, "_app", None)
    monkeypatch.setattr(cache_registry, "_RESET_HOOKS", {})

    build_app()

    assert build.follow_connector_meta_token_key in cache_registry._RESET_HOOKS.values()


def test_build_app_installs_redactor_at_tai_scope(monkeypatch):
    # The REAL ``build_app()`` wire: it installs the connector-secret redactor at
    # its default ``tai`` scope — a tai-family record is scrubbed, a host-app
    # record passes through untouched. Factory and scope are snapshotted and
    # restored so this test neither depends on nor leaks redactor state; the
    # singleton is reset so the first-build branch (where the install lives)
    # actually runs.
    from tai42_kit.logging import redaction as kit_redaction

    saved_factory = logging.getLogRecordFactory()
    saved_scope = kit_redaction._SCOPE
    logging.setLogRecordFactory(logging.LogRecord)
    kit_redaction._SCOPE = "tai"
    monkeypatch.setattr(instance, "_app", None)
    try:
        build_app()

        factory = logging.getLogRecordFactory()
        secret = '{"_meta": {"tai_hub.access_token": "WIRE-SECRET"}}'
        tai42_rec = factory("tai42_skeleton.connectors", logging.INFO, __file__, 1, secret, None, None)
        host_rec = factory("myhost.app", logging.INFO, __file__, 1, secret, None, None)
        assert "WIRE-SECRET" not in tai42_rec.getMessage()
        assert "WIRE-SECRET" in host_rec.getMessage()
    finally:
        logging.setLogRecordFactory(saved_factory)
        kit_redaction._SCOPE = saved_scope


def test_apply_logging_settings_applies_configured_level(monkeypatch, root_logger_restored):
    monkeypatch.setenv("TAI_LOG_LEVEL", "debug")
    reset_all_settings()

    build.apply_logging_settings()

    assert root_logger_restored.level == logging.DEBUG
    # A root handler with the kit format (which names the logger) is installed.
    formatter = root_logger_restored.handlers[0].formatter
    assert formatter is not None
    assert "%(name)s" in formatter._fmt  # type: ignore[union-attr]


def test_apply_logging_settings_reapplies_after_level_change(monkeypatch, root_logger_restored):
    # The reload path runs reset_all_settings() before the handler, so a changed
    # TAI_LOG_LEVEL is re-read and re-applied without a process restart.
    monkeypatch.setenv("TAI_LOG_LEVEL", "warning")
    reset_all_settings()
    build.apply_logging_settings()
    assert root_logger_restored.level == logging.WARNING

    monkeypatch.setenv("TAI_LOG_LEVEL", "error")
    reset_all_settings()
    build.apply_logging_settings()
    assert root_logger_restored.level == logging.ERROR


async def test_lifespan_enters_and_exits_router_lifespan(monkeypatch):
    # The lifespan opens the sub-app router lifespan and closes it on exit; it
    # does not itself tear down resources (that is app_context's job).
    events: list[str] = []

    @asynccontextmanager
    async def fake_router_lifespan(_app):
        events.append("router-open")
        try:
            yield
        finally:
            events.append("router-close")

    monkeypatch.setattr(instance.app.sub_app.mcp_sub_app_router, "lifespan", fake_router_lifespan)

    async with build.lifespan(instance.app):
        assert events == ["router-open"]

    assert events == ["router-open", "router-close"]


# --- the app's own readiness and drain declarations -------------------------


def test_a_rebuilt_singleton_declares_its_readiness_and_drain_again(monkeypatch):
    # Every build of the singleton declares the platform's readiness contributors and the
    # tool-runs drain budget on the app it builds, so a reset singleton rebuilds cleanly
    # and the fresh app carries its own declarations.
    monkeypatch.setattr(instance, "_app", None)
    first = build_app()
    monkeypatch.setattr(instance, "_app", None)
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://conversations")
    monkeypatch.setenv("TAI_TOOL_RUNS_SHUTDOWN_DRAIN_SECONDS", "23")
    reset_all_settings()
    try:
        second = build_app()
        assert second is not first
        assert "conversations" in [target.name for target in second.readiness.wired_targets()]
        assert second.drain_budgets.budget() == 23.0
    finally:
        monkeypatch.delenv("CONVERSATIONS_REDIS_URL")
        monkeypatch.delenv("TAI_TOOL_RUNS_SHUTDOWN_DRAIN_SECONDS")
        reset_all_settings()


def test_a_duplicate_declaration_within_one_app_is_refused(monkeypatch):
    monkeypatch.setattr(instance, "_app", None)
    app = build_app()
    with pytest.raises(ValueError, match="'bus'"):
        app.readiness.register("bus", list)
    with pytest.raises(ValueError, match="'tool_runs'"):
        app.drain_budgets.register("tool_runs", lambda: 1.0)


def test_a_failed_build_raises_its_own_error_again_on_the_next_build(monkeypatch):
    # A build that fails leaves no singleton and no half-made declarations behind, so the
    # next build fails on the same root cause rather than on a leftover registration.
    monkeypatch.setattr(instance, "_app", None)

    def _failing_install() -> None:
        raise RuntimeError("the redactor could not be installed")

    monkeypatch.setattr(build, "register_connector_log_redaction", _failing_install)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="the redactor could not be installed"):
            build_app()
    assert instance._app is None
