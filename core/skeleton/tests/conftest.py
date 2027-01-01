"""Suite-wide test infrastructure.

The provider-catalog listing serves the ``connector_category`` grouping rows when
the connector store is configured, reading them through the catalog store's pooled
``client_ctx``. A test that drives that read (the connectors suite sets
``CONNECTOR_STORE_*`` env) would otherwise open a real Postgres pool and hang on
the connection timeout. This suite is fully offline, so the autouse fixture below
injects a fake pooled Postgres client at the catalog store's ``client_ctx`` seam:
the real ``fetch_categories`` wiring runs, reads an empty category set, and returns
instantly.

Tests that exercise the category DB read itself patch their own client seam; this
fixture only covers the otherwise-incidental categories read.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

# ``prometheus_client`` freezes its value backend (the multiprocess mmap class vs
# the in-process mutex class) the first time it is imported, choosing mmap only
# when ``PROMETHEUS_MULTIPROC_DIR`` is already set. The writer entry points assert
# the mmap backend is active, mirroring production where the launcher sets this
# before any import. Point it at a fresh dir here — at conftest module-import
# time, before any test module imports ``prometheus_client`` — so a package-scoped
# skeleton run freezes mmap.
#
# The monitoring tests write real counters into that dir, and the health watch
# sums every per-pid file in it and keeps its alert state there, so each test
# process owns its own dir: the dir name carries the owning pid, and a value
# inherited from another process (the pytest-xdist controller, a shell export, a
# parent test run) is replaced, never shared. In a whole-repo run the rootdir
# conftest has already created this process's dir, and it stands. Tests that
# exercise the multiproc dir itself (render, wipe, the forked-family probe) point
# at their own tmp dirs.
if not os.path.basename(os.environ.get("PROMETHEUS_MULTIPROC_DIR", "")).startswith(
    _own_prefix := f"tai42_prometheus_{os.getpid()}_"
):
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = tempfile.mkdtemp(prefix=_own_prefix)
    atexit.register(shutil.rmtree, os.environ["PROMETHEUS_MULTIPROC_DIR"], ignore_errors=True)

# Every test reads the command line's output from one wide, plain terminal, whatever the
# runner's own is. Typer forces a coloured terminal where GITHUB_ACTIONS, FORCE_COLOR or
# PY_COLORS is set, and rich sizes a forced dumb terminal at 80 columns unless both COLUMNS
# and LINES are given, so all four are pinned.
os.environ.update(COLUMNS="200", LINES="50", NO_COLOR="1", TERM="dumb")

# The manifest-driven suites name fixture packages by dotted path
# (``tests.presets._fixtures``, ``tests.app._fixtures.extended_tools``) that the app's
# own importer resolves through ``importlib`` and, on reload, pops from
# ``sys.modules`` to re-import. Under ``--import-mode=importlib`` pytest never puts
# the package root on ``sys.path``, so a popped ``tests.*`` module would be
# unfindable. Anchor ``tests`` as a discoverable namespace package by putting the
# package root on ``sys.path`` — the implicit prepend-mode behavior, made explicit.
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncio
import copy
import logging
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import ExitStack, asynccontextmanager
from types import MethodType, ModuleType, SimpleNamespace
from typing import Any

import fakeredis
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tai42_contract.app import tai42_app
from tai42_contract.config.manager import CONFIG_DIR_ENV
from tai42_contract.interactions import reset_resume_continuation_tool, set_resume_continuation_tool
from tai42_contract.presets import PresetOwnership
from tai42_contract.states import StateContext
from tai42_contract.tools import tool_call_frame
from tai42_kit.backend import stored_schedules
from tai42_kit.clients.base import advance_client_epoch
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.doors import register_door
from tai42_kit.monitoring.otel import OtelWriter
from tai42_kit.sandbox.conformance_harness import ledger_on
from tai42_kit.sandbox.open_reach_testing import open_reach_in_force
from tai42_kit.sandbox.reach_in_force import put_reach_in_force
from tai42_kit.settings import reset_all_settings, unbind_respawn_class_env
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, bind_library_provider, pinned

import tai42_skeleton.access_control.policy_version as policy_version
import tai42_skeleton.channels.notifications_sink as notifications_sink
import tai42_skeleton.connectors.custom.store as custom_connector_store
import tai42_skeleton.connectors.store.catalog_store as catalog_store
import tai42_skeleton.db.boot_gate as boot_gate
import tai42_skeleton.db.locks as db_locks
import tai42_skeleton.marketplace.environments.boot_verification as boot_verification
import tai42_skeleton.media_formats.store as media_conversions_store
import tai42_skeleton.runs.store as runs_store
import tai42_skeleton.states.db as states_db
import tai42_skeleton.tool_meta.store as tool_meta_store
import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.app import instance as app_instance
from tai42_skeleton.app.core_doors import declare_core_doors
from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.app.lifecycle.lifespan import LifespanMixin
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.app.writer_exit import WriterExitScope
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL, CallerIdentity
from tai42_skeleton.config.deployment_env import capture_deployment_env, reset_deployment_env
from tai42_skeleton.db import owned_rows
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.monitoring import init_monitoring, reset_monitoring
from tai42_skeleton.operations.model_call import thread_lease as model_call_thread_lease
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.presets.store import PresetStoreView
from tai42_skeleton.runs.chokepoint import RunRecord
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools import dispatch_scope as dispatch_scope_module

from ._boot_read_bus import bus_built_as_the_boot_read
from ._deployment_settings import shut_out_host_database_and_env_file
from ._env_gated_tiers import real_pg_given
from ._fakes.access_control_gate import set_access_control, set_execution_gate
from ._fakes.advisory_locks import FakeAdvisoryLocks
from ._fakes.bus import FakeBus
from ._fakes.caller_identity import bound_caller_identity, deployment_caller
from ._fakes.fork_gate_exclusive import ExclusiveForkGateHolder
from ._fakes.hook_runs import HookRunsHarness, fresh_runtime
from ._fakes.interactions_redis import FakeRedis
from ._fakes.jq_library_rows import install_library_rows
from ._fakes.otel_monitoring import OtelSpanCapture, OtelWriterMonitoring
from ._fakes.ownership_check import admit_every_use, every_registered_preset, held_by_no_record, set_ownership_gate
from ._fakes.person_limits import MemoryPersonLimits, install_person_limits
from ._fakes.preset_ownership import DEPLOYMENT_PRESET
from ._fakes.publications_pg import FakePublicationsPg
from ._fakes.recording_monitoring import RecordingMonitoring
from ._fakes.schedule_store import FakeScheduleStore, register_fake_schedule_store
from ._identity_provider import DEFAULT_IDENTITY_PROVIDER, keep_identity_provider_registered
from ._integration_loop_release import integration_test_releases_its_loop, loop_resources_released
from ._interactions_store import configure_interactions_store
from ._module_identity import preserved_own_modules, restore_states_module_identity
from ._probe_state import declare_probe_state
from ._process_app import sole_active_auth_providers
from ._route_door import TEST_ROUTES_DOOR
from ._staged_generations import preserved_staged_generations
from ._writer_exit_edge import stand_in_edge
from .access_control.conftest import (
    FakeAccessControlPg,
    fake_app_bound,
    install_access_control_pg,
    install_access_control_stores,
)
from .access_control.conftest import FakeRedis as AccessControlRedis
from .connectors.credential_path import owner_loop
from .conversations.conftest import FakeRecordRedis, serve_conversations_from_fake_redis
from .runs.conftest import FakeRunIndexPg
from .states.conftest import FakeStatesPg, serve_empty_states_store, serve_fake_states_pg
from .tool_meta.conftest import FakeToolMetaPg, make_pg_ctx
from .versioning.conftest import FakeVersioningPg, serve_fake_versioning_pg

# The boot's declaring step, before any test module imports a router naming one of these doors,
# and the door the suite's own routes register under.
declare_core_doors()
register_door(TEST_ROUTES_DOOR)

# The ``file`` provider's config dir, an empty one of this process's own, set before the process
# app is built: the app keeps the dir it is built with, and the default is the host's ``/app``.
# Its manifest is the dir's own, whatever manifest the host's ``TAI_MANIFEST_PATH`` names. A test of a
# config dir or a manifest path sets its own.
os.environ[CONFIG_DIR_ENV] = tempfile.mkdtemp(prefix="tai42_config_dir_")
atexit.register(shutil.rmtree, os.environ[CONFIG_DIR_ENV], ignore_errors=True)
os.environ.pop("TAI_MANIFEST_PATH", None)


@pytest.fixture
def acting_deployment() -> Iterator[None]:
    """The deployment's own identity bound, as the guard binds it for every request with access control off."""
    with deployment_caller():
        yield


@pytest.fixture
def ownership_gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ownership rule as with access control off: the deployment's own principal owns every record."""
    set_ownership_gate(monkeypatch, enable=False)


@pytest.fixture
def execution_gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control off for the ``runs_as`` write rule and the ownership rule."""
    set_execution_gate(monkeypatch, enable=False)


@pytest.fixture
def execution_gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on for the ``runs_as`` write rule and the ownership rule."""
    set_execution_gate(monkeypatch, enable=True)


@pytest.fixture
def access_control_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control off for the rest of the test, for every reader of the access-control settings."""
    set_access_control(monkeypatch, enable=False)


@pytest.fixture
def ac_env(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """A fake access-control backend: an empty PG (routes + policies) and a shared
    Redis, wired over the store/verifier/policy client seams, under access control on.
    Returns the PG so a test seeds routes/policies on it."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    install_access_control_stores(monkeypatch, pg, AccessControlRedis())
    return pg


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Iterator[Any]:
    """Collect a node with the process app bound, as the runtime imports every module under it, and
    :func:`shut_out_host_database_and_env_file` in force.

    A sub-folder's conftest loads before this hook reaches the folder, so one importing such a
    module binds the process app around that import itself.
    """
    with shut_out_host_database_and_env_file(), tai42_app.bound(app_instance.build_app()):
        return (yield)


@pytest.fixture(autouse=True)
def _process_app_unbound() -> Iterator[None]:
    """Each test starts with no app bound and leaves the handle as it found it.

    A boot during a test binds the process app, and nothing unbinds it.
    """
    with tai42_app.bound(None):
        yield


@pytest.fixture
def process_app_bound() -> Iterator[TaiMCP]:
    """The process app bound onto ``tai42_app`` for the test, the binding on entry restored after it."""
    app = app_instance.build_app()
    with tai42_app.bound(app):
        yield app


@pytest.fixture
def process_app_with_empty_manifest(process_app_bound: TaiMCP, monkeypatch: pytest.MonkeyPatch) -> TaiMCP:
    """The process app bound for the test with an empty live manifest, as a started app reads it."""
    monkeypatch.setattr(process_app_bound, "_manifest", Manifest.model_validate({}), raising=False)
    return process_app_bound


@pytest.fixture
def bound_app() -> Iterator[Any]:
    """A fake app bound onto ``tai42_app`` for the test."""
    with fake_app_bound() as app:
        yield app


@pytest.fixture
def versioning_pg(monkeypatch: pytest.MonkeyPatch, _offline_tool_meta_store: FakeToolMetaPg) -> FakeVersioningPg:
    """The versioning store over a fresh in-memory Postgres, the tool overlay's tables in the same database."""
    fake = serve_fake_versioning_pg(monkeypatch)
    fake.tool_meta = _offline_tool_meta_store
    return fake


@pytest.fixture
def library_evictions_land(monkeypatch: pytest.MonkeyPatch) -> None:
    """The jq library's fleet eviction after a committed attachment write answers, no worker bus run."""

    async def landed() -> None:
        return None

    monkeypatch.setattr("tai42_skeleton.jq_library.evictions.evict_library", landed)


@pytest.fixture
def states_pg(monkeypatch: pytest.MonkeyPatch) -> FakeStatesPg:
    """The states store over a fresh in-memory Postgres."""
    return serve_fake_states_pg(monkeypatch)


@pytest.fixture
async def probe_state_facet(
    states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch, acting_deployment: None, ownership_gate_off: None
) -> StatesFacet:
    """The states facet serving ``probe-state`` over the in-memory states store."""
    return await declare_probe_state(monkeypatch)


@pytest.fixture
def conversations_env(monkeypatch: pytest.MonkeyPatch) -> FakeRecordRedis:
    """The conversations stores over one fresh fake record Redis, the turn's identity and authorization seams
    admitting."""
    return serve_conversations_from_fake_redis(monkeypatch)


@pytest.fixture
def parkable_tool_call() -> Iterator[None]:
    """Bind the resume continuation tool, the execution identity the continuation is later rebound as, and a
    tool-call frame, whose run-delivery identity a parkable run carries; all are reset after the test."""
    tool_token = set_resume_continuation_tool("resume_tool")
    id_token = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    with tool_call_frame():
        yield
    reset_execution_identity(id_token)
    reset_resume_continuation_tool(tool_token)


@pytest.fixture
def preset_use_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A preset dispatched or listed with no record its caller may use: the use check is not what the test proves."""
    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.assert_dispatch_usable", admit_every_use)
    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.usable_preset_names", every_registered_preset)
    monkeypatch.setattr("tai42_skeleton.tools.held_names.HeldNames.owner_holding", held_by_no_record)


@pytest.fixture
def every_preset_has_an_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A preset bound from no stored record is the deployment's: the owner its own state binding is read with."""

    async def owned(_store: PresetStoreView, _name: str) -> PresetOwnership:
        return DEPLOYMENT_PRESET

    monkeypatch.setattr(PresetStoreView, "preset_ownership", owned)


@pytest.fixture
def as_the_platform() -> Iterator[None]:
    """The test's dispatches run as the platform acting for itself: what a tool does is tested, not who runs it."""
    with execution_identity_scope(INTERNAL_PRINCIPAL):
        yield


@pytest.fixture
def a_logged_in_caller() -> Iterator[None]:
    """The request's caller ``alice`` is logged in, bound as the guard binds it: its execution identity and its id."""
    with bound_caller_identity("alice"):
        yield


@pytest.fixture
def door_context() -> Iterator[StateContext]:
    """A door's deposit for a test writing state below its door: ``api:tools``, no subject, no thread."""
    context = StateContext(door=API_TOOLS_DOOR.name, candidates=None, thread=None)
    with state_context(context):
        yield context


@pytest.fixture
async def writer_exit_edge() -> AsyncIterator[WriterExitScope]:
    """The edge a door's change answers on, for a test driving the door below its edge (:func:`stand_in_edge`)."""
    async with stand_in_edge() as exits:
        yield exits


@pytest.fixture
def http_edge(monkeypatch: pytest.MonkeyPatch, writer_exit_edge: WriterExitScope) -> FakeBus:
    """The HTTP edge a request runs under, for a test calling route handlers directly.

    The writer-exit scope :class:`~tai42_skeleton.middleware.writer_exit.WriterExitMiddleware`
    opens (``writer_exit_edge``), on an app whose worker bus is a fake bus member: a route declaring
    ``holds_writer_exit`` holds that bus's exit. A test installing its own bus replaces it.
    """
    from tai42_skeleton.app import instance

    bus = FakeBus(origin="serve-writer", remotes=[])
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


@pytest.fixture
def serving(monkeypatch: pytest.MonkeyPatch) -> Iterator[asyncio.AbstractEventLoop]:
    """A running serving loop in its own thread, bound by the built app."""
    from tai42_skeleton.app import instance

    with owner_loop() as loop:
        monkeypatch.setattr(instance, "_app", SimpleNamespace(serving_loop=lambda: loop))
        yield loop


@pytest.fixture
async def serving_here(monkeypatch: pytest.MonkeyPatch) -> asyncio.AbstractEventLoop:
    """The test's own loop, bound as the serving loop by the built app, which holds no mounted server."""
    from tai42_skeleton.app import instance

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(instance, "_app", SimpleNamespace(serving_loop=lambda: loop, _mounted_servers={}))
    return loop


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def ledger_redis() -> Iterator[fakeredis.FakeAsyncRedis]:
    """Every sandbox ledger of the test on one in-process Redis with Lua, as two workers share one."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    with ledger_on(redis):
        yield redis


@pytest.fixture
def open_reach() -> Iterator[None]:
    """The open reach in force for the test."""
    with open_reach_in_force():
        yield


@pytest.fixture(autouse=True)
def _no_schedule_store() -> Iterator[None]:
    """Each test starts with no scheduling backend's store, whatever an earlier boot registered."""
    with stored_schedules.registrations_fresh():
        yield


@pytest.fixture
def schedule_store(_no_schedule_store: None) -> FakeScheduleStore:
    """The store of an installed scheduling backend, holding no schedule until the test gives it some.

    A start of the app after it builds a generation without it.
    """
    return register_fake_schedule_store()


@pytest.fixture(autouse=True)
def no_reach_left() -> Iterator[None]:
    """Whatever reach a test held in force goes with it."""
    yield
    put_reach_in_force(None)


@pytest.fixture
def sink_redis(monkeypatch: pytest.MonkeyPatch, fake_redis: FakeRedis) -> FakeRedis:
    """The in-app notifications feed on ``fake_redis``, its interactions store configured so the
    feed write's OFF guard passes (only that gate reads the env; the fake connection stands in)."""
    configure_interactions_store(monkeypatch)

    monkeypatch.setattr(notifications_sink, "client_ctx", client_ctx_yielding(fake_redis))
    return fake_redis


@pytest.fixture
def admin_caller() -> Iterator[None]:
    """Bind an administrator account as the execution identity: every holder a gate or preview renders reads by name."""
    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import CallerIdentity

    admin = CallerIdentity(
        user_id="admin", principal="admin", is_admin=True, principal_is_admin=True, key_fingerprint=""
    )
    with execution_identity_scope(admin):
        yield


@pytest.fixture
def process_env_restored() -> Iterator[None]:
    """Restore ``os.environ`` and the applied-env key tracker after a test that writes the process env (a boot
    read, a build+swap, a reload)."""
    from tai42_skeleton.app import applied_env

    snapshot = dict(os.environ)
    loaded_before = set(applied_env._loaded_env_keys)
    yield
    os.environ.clear()
    os.environ.update(snapshot)
    applied_env._loaded_env_keys = loaded_before


@pytest.fixture
def serving_generation_cleared() -> Iterator[None]:
    """Clear the epoch's serving generation and restore the applied-env key tracker after a test that runs a real
    epoch build."""
    from tai42_skeleton.app import applied_env
    from tai42_skeleton.app import epoch as epoch_mod

    loaded_before = set(applied_env._loaded_env_keys)
    try:
        yield
    finally:
        for name in ("_current", "_serving_slot"):
            setattr(epoch_mod, name, None)
        applied_env._loaded_env_keys = loaded_before


@pytest.fixture
def exclusive_fork_gate() -> Iterator[ExclusiveForkGateHolder]:
    """A holder of the fork gate's exclusive side, ended (its thread joined) after the test."""
    holder = ExclusiveForkGateHolder()
    yield holder
    holder.end()


@pytest.fixture
def monitoring_registry_cleared() -> Iterator[None]:
    """No monitoring backend registered at the test's start and end, so the process-global registry leaks none."""
    reset_monitoring()
    yield
    reset_monitoring()


@pytest.fixture
def otel_monitoring(monkeypatch: pytest.MonkeyPatch, monitoring_registry_cleared: None) -> Iterator[OtelSpanCapture]:
    """An ``OtelWriter`` over an in-memory span exporter installed as the monitoring backend, shut down after."""
    monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", "true")
    exporter = InMemorySpanExporter()
    writer = OtelWriter(exporter=exporter)
    init_monitoring(OtelWriterMonitoring(writer))
    yield OtelSpanCapture(writer, exporter)
    writer.shutdown()


@pytest.fixture
def recording_monitoring(monitoring_registry_cleared: None) -> RecordingMonitoring:
    """A ``RecordingMonitoring`` installed as the process monitoring backend for the test."""
    backend = RecordingMonitoring()
    init_monitoring(backend)
    return backend


@pytest.fixture
def active_auth_providers() -> Iterator[dict[str, Any]]:
    """The serving core's recorded auth providers, emptied for the test and restored after it."""
    with sole_active_auth_providers({}) as recorded:
        yield recorded


@pytest.fixture
def register_channel() -> Iterator[Callable[[str, Any], Any]]:
    """Empty the channel registry and yield a function that registers a channel under a name through the
    ``tai42_app`` handle, bound to the process app for the test; the registry is emptied again after it."""
    from tai42_skeleton.app import instance

    instance.app._channel_registry.reset()

    def _register(name: str, channel: Any) -> Any:
        tai42_app.channels.register(name, channel)
        return channel

    with tai42_app.bound(instance.app):
        yield _register
    instance.app._channel_registry.reset()


@pytest.fixture
def fake_client_ctx(fake_redis: FakeRedis):
    """A drop-in for ``tai42_kit.clients.client_ctx`` that yields the shared fake
    for any client class, ignoring pool/fresh."""

    return client_ctx_yielding(fake_redis)


@pytest.fixture
def serve_tools(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Make every app's tool facet, the process app's among them, also serve the given names, for this test.

    A write door looks every tool name it stores up through ``instance.app.tools.has_tool``;
    a test whose door stores a name its fakes run calls ``serve_tools("name", ...)`` first.
    The full listing ``get_tools`` serves the same names.
    """
    from tai42_skeleton.app import instance

    facet = type(instance.build_app().tools)
    real_get_tools = facet.get_tools
    real_has_tool = facet.has_tool
    served: dict[str, object] = {}

    async def _get_tools(self: Any) -> dict[str, object]:
        return {**await real_get_tools(self), **served}

    async def _has_tool(self: Any, key: str) -> bool:
        return key in served or await real_has_tool(self, key)

    # Patched on the class: an undone patch of an object's method leaves the method on the object,
    # where it hides every later patch of the class.
    monkeypatch.setattr(facet, "get_tools", _get_tools)
    monkeypatch.setattr(facet, "has_tool", _has_tool)

    def _serve(*names: str) -> None:
        served.update({name: object() for name in names})

    return _serve


@pytest.fixture
def run_rows(monkeypatch: pytest.MonkeyPatch) -> list[RunRecord]:
    """The run row each outermost dispatch opens, in order."""
    rows: list[RunRecord] = []

    @asynccontextmanager
    async def _record(**_kwargs: Any) -> AsyncIterator[RunRecord]:
        rows.append(RunRecord())
        yield rows[-1]

    monkeypatch.setattr(dispatch_scope_module, "record_outermost_run", _record)
    return rows


@pytest.fixture
def bind_sub_mcp_router(monkeypatch: pytest.MonkeyPatch) -> Callable[[object], None]:
    """Make the process app's sub-MCP router the given fake, for this test.

    The store-first sub-MCP service binds through the process app's own router
    (``build_app().sub_app.mcp_sub_app_router``), not through ``tai42_app``.
    """
    from tai42_skeleton.app import instance

    def _bind(router: object) -> None:
        monkeypatch.setattr(instance.build_app(), "_mcp_sub_app_router", router)

    return _bind


@pytest.fixture
def built_sub_mcp_servers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every sub-MCP server a mount builds, in build order."""
    import tai42_skeleton.app.sub_mcp_app as sub_mcp_module

    built: list[Any] = []
    real_fastmcp = sub_mcp_module.FastMCP

    class _Recording(real_fastmcp):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(sub_mcp_module, "FastMCP", _Recording)
    return built


class _FakeCursor:
    """Records nothing and returns no rows — the offline catalog is empty."""

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, *args, **kwargs) -> None:
        return None

    async def fetchall(self) -> list:
        return []


class _FakeConn:
    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self) -> _FakeCursor:
        return _FakeCursor()


class _FakePool:
    def connection(self) -> _FakeConn:
        return _FakeConn()


@pytest.fixture(autouse=True)
def _preserve_generation_globals() -> Iterator[None]:
    """Restore every per-generation global around each test.

    An app boot rewrites the committed generations (the connector, identity, accounts,
    operation, monitoring and Studio registries, and the route registry's shape index) from
    its own manifest, and an epoch build promotes a staged generation over them. A test that
    boots a narrow manifest, or drives a build with a no-op rebuild, leaves those globals
    holding only what it registered; the router and plugin modules stay cached in
    ``sys.modules``, so nothing repopulates them for the next test on the same worker. Every
    later reader then sees the narrowed surface, e.g. the access-control verifier no longer
    matching a declared-public route. Autouse fixtures of one conftest run in name order; the
    snapshot is taken on entry and the restore on exit of this fixture, so a registration
    another autouse fixture makes before it is part of the restored state and one made after
    it is undone with the test. The platform's own modules a failed boot left dropped are cached
    again beside them."""
    with preserved_own_modules(), preserved_staged_generations():
        yield


@pytest.fixture
def monkeypatch(_preserve_generation_globals: None, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """pytest's ``monkeypatch``, set up after the generation snapshot so that its undo runs before the restore.

    The restore removes every attribute the snapshot does not hold. Run first, it would take a
    method patched on a staged registry, and the undo would find nothing to remove.
    """
    return monkeypatch


# ``app_context`` as the app defines it: it joins the bus the boot manifest read built.
_APP_CONTEXT_REQUIRING_THE_BOOT_READ = LifespanMixin.app_context


@pytest.fixture(autouse=True)
def _bus_built_as_the_boot_read_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build the worker bus a test's ``app_context`` joins, as the boot manifest read does, when nothing built one.

    A serving entrypoint enters ``app_context`` after ``read_boot_manifest``, which builds the
    process's one bus. Most tests enter the lifespan directly, so an app with no bus gets the
    one ``_build_bus`` makes for a serve worker, and loses it again when the lifespan exits; a
    bus the test placed itself stays. ``app_context_requiring_the_boot_read`` turns this off.

    The process app starts every test with no bus, and a bus the test or its boot read left on it
    goes with the test: a bus serves one process life, and one that left refuses every later change.
    """
    monkeypatch.setattr(app_instance.app, "_bus", None)
    real = _APP_CONTEXT_REQUIRING_THE_BOOT_READ

    @asynccontextmanager
    async def app_context(self: Any, manifest: Any) -> AsyncIterator[Any]:
        with bus_built_as_the_boot_read(self):
            async with real(self, manifest) as entered:
                yield entered

    monkeypatch.setattr(LifespanMixin, "app_context", app_context)


@pytest.fixture
def app_context_requiring_the_boot_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """``app_context`` as the app defines it: entering without the bus the boot manifest read builds raises."""
    monkeypatch.setattr(LifespanMixin, "app_context", _APP_CONTEXT_REQUIRING_THE_BOOT_READ)


@pytest.fixture(autouse=True)
def _app_storage_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every generation of an app an empty in-memory storage, as a stored file needs a provider.

    A test of an app without a storage, or with a provider of its own, installs that.
    """
    from tests._fakes.app_storage import install_app_storage
    from tests._fakes.memory_storage import InMemoryBytesStorage

    install_app_storage(monkeypatch, InMemoryBytesStorage())


@pytest.fixture(autouse=True)
def _stored_file_records_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the stored files' ownership records in memory, empty: a test stages each stored file it reads.

    The suite's skeleton database names no reachable host, so every read of the records would
    fail on the network; a test of the records' Postgres store installs its own.
    """
    from tests._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership

    install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


@pytest.fixture(autouse=True)
def _template_delete_referees_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the process app an empty template-delete referee registry, opened as a start opens it.

    Most tests reach a stored-file delete on the process app without entering its lifespan; a test
    of a process that never started installs a closed registry of its own.
    """
    from tests._fakes.template_holders import fresh_referees

    fresh_referees(monkeypatch)


@pytest.fixture(autouse=True)
def _model_call_threads_held_by_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold a model call's thread as a deployment of one worker does, whatever an earlier test's boot chose.

    A process chooses it once, at its first boot; a test of the choice, or of the lease in Redis, makes its own.
    """
    monkeypatch.setattr(model_call_thread_lease, "_choice", None)
    model_call_thread_lease.choose_thread_drive_lease(redis_configured=False, workers=1, execution_backend=False)


@pytest.fixture(autouse=True)
def person_limits(monkeypatch: pytest.MonkeyPatch) -> MemoryPersonLimits:
    """Keep the per-person overrides in memory, empty; a test of their Postgres store installs its own."""
    return install_person_limits(monkeypatch, MemoryPersonLimits())


@pytest.fixture(autouse=True)
def _deployment_env_of_its_own() -> Iterator[None]:
    """Capture the deployment env afresh for each test, and forget it afterwards.

    A deployed process captures its deployment env once, at its first stored-env apply. The
    suite runs many boots in one process, so each test starts from a capture of the env it
    begins with: a name the test itself sets afterwards is not set by the deployment unless
    the test captures the env again.
    """
    reset_deployment_env()
    capture_deployment_env()
    yield
    reset_deployment_env()


@pytest.fixture(autouse=True)
def _process_app_methods_read_from_their_classes() -> None:
    """Start each test with every method of the process app, and of each object it holds, read from its class.

    ``monkeypatch.setattr(app, "start", ...)`` undone leaves the bound method on the object,
    where it hides the class's method from every later test that patches the class.
    """
    seen: set[int] = set()
    held: list[Any] = [app_instance.app]
    while held:
        obj = held.pop()
        if id(obj) in seen or isinstance(obj, type | ModuleType) or not hasattr(obj, "__dict__"):
            continue
        seen.add(id(obj))
        for name, value in list(vars(obj).items()):
            if isinstance(value, MethodType) and value.__self__ is obj and hasattr(type(obj), name):
                del vars(obj)[name]
            else:
                held.append(value)


@pytest.fixture(autouse=True)
def _respawn_class_env_unbound() -> Iterator[None]:
    """Leave the kit's bound respawn-class env unbound after each test.

    A test that runs the boot env bridge binds every registered respawn-class setting to its
    env; without a lifespan teardown that binding would outlive the test and judge the next
    test's reloads against this test's env.
    """
    yield
    unbind_respawn_class_env()


class _NoLibraryProvider:
    """A jq library provider of no library, held by the kit while a fixture reads the provider it replaces."""

    async def view_of(self, owner: str | None) -> JqLibrary:
        return NO_LIBRARY

    def note_reads(self, files: Iterable[str]) -> None:
        """Nothing is recorded."""


@pytest.fixture(autouse=True)
def _jq_library_provider_restored() -> Iterator[None]:
    """Give the kit back, after each test, the jq library provider it held before.

    Starting an app binds that app's stored library as the kit's provider, and nothing unbinds it: without this,
    a later test's jq programs would load the library through an app whose lifespan has ended and whose bus is
    gone, so its proof has no fleet to run on.
    """
    before = bind_library_provider(_NoLibraryProvider())
    bind_library_provider(before)
    yield
    bind_library_provider(before)


@pytest.fixture
def empty_jq_library(_jq_library_provider_restored: None) -> Iterator[None]:
    """The empty jq library bound around the test and every principal's view, for programs calling no function of it."""
    bind_library_provider(_NoLibraryProvider())
    with pinned(NO_LIBRARY):
        yield


@pytest.fixture(autouse=True)
def _generation_number_of_its_own() -> None:
    """Start every test under a client epoch no earlier test on the worker used.

    The process-wide client epoch numbers the serving generations and stamps every settings
    instance; a retire sweeps the settings stamped with the number it retires. The process
    app keeps the settings of the last generation a test served (its access-control chain
    and identity provider hold them), stamped with that test's number. Advancing at the
    start of each test leaves those settings under a number no generation of this test is
    given, so a retire here sweeps and reports only this test's own settings, whichever
    test ran before it.
    """
    advance_client_epoch()


@pytest.fixture(autouse=True)
def route_registry_restored(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give every test the process route registry's records as they stood, and put them back after it.

    The dedup map is never cleared and a boot, a reload or a record writes the route generation (a
    cold boot clears the committed one in place), so a route a test adds or a generation it builds
    would otherwise outlive the test.
    """
    from tai42_skeleton.app.route_registry import route_registry

    committed = route_registry._generation.committed()
    kept = (dict(committed.served), list(committed.shapes), committed.control_plane_mount)
    monkeypatch.setattr(route_registry, "_routes", dict(route_registry._routes))
    monkeypatch.setattr(route_registry, "_generation", copy.copy(route_registry._generation))
    yield
    committed.served, committed.shapes, committed.control_plane_mount = kept
    route_registry._version += 1


@pytest.fixture
def streamable_http_mounted(monkeypatch: pytest.MonkeyPatch, route_registry_restored: None) -> None:
    """Record the streamable-http transport at its default ``/mcp`` path, as a served app does.

    The control-plane prefix set (``RouteRegistry.control_plane_prefixes``) is ``/api`` plus
    the recorded transport path, so a test of the ``/mcp`` exclusion records the transport
    the way ``http_app`` does instead of depending on an app an earlier test happened to
    build in the same worker. The process registry's records are restored afterwards.
    """
    from tai42_skeleton.app.serving_core import record_streamable_http_surface

    record_streamable_http_surface("/mcp", stateless=False)


@pytest.fixture(autouse=True, scope="session")
def _load_full_route_universe():
    """Load the whole offline route universe once per worker, before any test boots an app.

    ``load_api_routes`` / ``load_all_routes`` return ``route_registry.routes()`` — the
    process-wide dedup map of every registered route. The shared importer fills that map
    from the WHOLE ``tai42_skeleton.routers`` package in an unbound/offline process, but
    a STARTED app narrows the import to its manifest's effective router set. The process
    app is a singleton whose ``_manifest`` a boot sets and never clears, and tests bind
    that singleton onto ``tai42_app``, so a test that boots a narrow manifest leaves the
    singleton answering a narrowed effective set. A later
    offline reader on the same xdist worker then takes the narrowed import branch, and if
    no full import has run first the dedup map is missing the routers the narrow boot
    omitted — a ``@covers`` attribution, a generated route-column table, or an OpenAPI
    assertion for one of those routes reads as stale and reds, nondeterministically by
    boot order.

    Import the whole router package up front under the offline spec harness so the dedup
    map is complete before any boot runs. The map only grows — a core ``/api`` route is
    never removed, and a narrow boot only pops and re-registers its own subset — so one
    load per worker keeps every offline reader enumerating the full surface each expects,
    independent of boot order."""
    from tai42_skeleton.app.route_registry import _import_all_router_modules, _SpecApp

    with tai42_app.bound(_SpecApp()):
        _import_all_router_modules()


@pytest.fixture(autouse=True)
def _fresh_hook_runs_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test its own hook-run attempt registry, stopping flag and slot count."""
    fresh_runtime(monkeypatch)


@pytest.fixture
async def hook_runs(monkeypatch: pytest.MonkeyPatch):
    """Run the test's accepted hook runs in its event loop; at teardown none may be left running."""
    harness = HookRunsHarness(monkeypatch)
    yield harness
    await harness.close()


@pytest.fixture(autouse=True)
def _reset_settings_caches_between_tests():
    """Drop every cached settings accessor and settings-derived singleton around each test.

    Accessors such as ``interactions_settings`` and singletons such as the
    conversations manager snapshot their env once and cache it process-wide (only
    ``reset_all_settings`` clears them). A test that sets an env like
    ``INTERACTIONS_REDIS_URL`` / ``CONVERSATIONS_REDIS_URL`` and one that leaves it
    unset then read the same stale value. Resetting before and after each test keeps
    a value cached under one env from being read by a test running under the other —
    the leak parallel workers hit, running tests from different files in an
    unpredictable order within one process.

    A test that registers a CLI process's state leaves a reset hook that reads fastmcp's
    process-wide settings again; it goes first, so no reset after the test runs it."""
    from tai42_kit.settings import cache_registry

    from tai42_skeleton.app.fastmcp_settings import follow_applied_env

    reset_all_settings()
    yield
    cache_registry._RESET_HOOKS.pop(cache_registry._key(follow_applied_env), None)
    reset_all_settings()


@pytest.fixture(autouse=True)
def _offline_connector_categories(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog_store, "client_ctx", client_ctx_yielding(_FakePool()))


@pytest.fixture(autouse=True)
def _offline_schema_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The boot-time schema gate (:func:`assert_deployment_schemas_applied`) reads the
    ``tai_schema_history`` table through the kit runner for every chain it checks — a chain
    whose component database is configured. An offline app-boot test that sets the database password (to
    turn a feature ON) but fakes that store's Postgres would otherwise have the gate reach
    for a real Postgres it never provided. Neutralize it by reporting every component
    database as unconfigured to the gate — the same offline posture the store-seam fakes
    above take. The gate's own suite (``tests/db/test_boot_gate.py``) re-patches this seam
    to drive the configured / pending / refusal branches."""
    monkeypatch.setattr(boot_gate, "component_store_configured", lambda component: False)
    # The ``states`` seed applier reads the store only when configured. Report it
    # unconfigured too, so an offline app-boot that sets the database password (to turn
    # another feature ON) does not have it reach a Postgres it never provided. The states
    # store/service suites drive the configured behavior directly (fake store / real PG).
    monkeypatch.setattr(states_db, "states_store_configured", lambda: False)


@pytest.fixture(autouse=True)
def _offline_boot_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    """The once-per-process plugin environment verification at the first epoch build reads
    the install store under the shared fleet lock whenever the skeleton database is
    configured. An offline app-boot test that sets the database password (to turn a feature
    ON) would otherwise have it reach a Postgres it never provided. Report the database as
    unconfigured to it, and start every test with the process unverified so each boot
    meets the gate as a first boot. Its own suites
    (``tests/marketplace/test_environments_boot_verification.py``,
    ``tests/app/lifecycle/test_manifest_imports_verification.py``) re-patch this seam."""
    monkeypatch.setattr(boot_verification, "component_store_configured", lambda component: False)
    monkeypatch.setattr(boot_verification._VERIFIED, "done", False)


@pytest.fixture(autouse=True)
def _offline_custom_connectors(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every epoch build reads the custom connectors' records whenever the skeleton database is
    configured. An offline app-boot test that sets the database password (to turn a feature ON) would
    otherwise have it reach a Postgres it never provided. Report the database as unconfigured to that
    store, so no custom connector is held; a real-Postgres test keeps the genuine seam, and a test of a
    custom connector re-patches the read it drives."""
    if request.node.get_closest_marker("integration") is None:
        monkeypatch.setattr(custom_connector_store, "component_store_configured", lambda component: False)


@pytest.fixture(autouse=True)
def _offline_publication_settings(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every rename, delete and unpick of a tool reads the publications' settings whenever the skeleton
    database is configured. An offline test of one would otherwise have it reach a Postgres it never
    provided. Serve the owned rows' ``client_ctx`` from an in-memory Postgres holding no publication; a
    real-Postgres test keeps the genuine seam, and a test of a store of owned rows serves its own."""
    if request.node.get_closest_marker("integration") is None:
        monkeypatch.setattr(owned_rows, "client_ctx", client_ctx_yielding(FakePublicationsPg()))


@pytest.fixture(autouse=True)
def _offline_media_conversions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every rename and delete of a tool reads the media conversions that name it whenever the skeleton database
    is configured. An offline test that drives one with the database on would otherwise reach a Postgres it never
    provided. Report the database as unconfigured to the store's reads, so no conversion stands; a test of the
    conversions serves its own. Under the live Postgres ``TAI42_SKELETON_REAL_PG`` gives this stands down."""
    if real_pg_given():
        return
    monkeypatch.setattr(media_conversions_store, "component_store_configured", lambda component: False)


@pytest.fixture(autouse=True)
def _offline_versioned_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The versioned-document store's boot handlers (role seeding, preset
    rehydration) open Postgres through the store's own pooled ``client_ctx`` whenever
    the skeleton database is configured. An offline app-boot test that configures the
    database (to turn another feature ON) would otherwise have those handlers reach a
    real Postgres. Fake the store's seam with the stateful in-memory ``FakeVersioningPg``
    so the boot handlers run against it and return instantly. The versioning/preset
    suites re-patch this seam with their own fresh fake to assert store behavior."""
    fake = FakeVersioningPg()

    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx_yielding(fake))


@pytest.fixture(autouse=True)
def _offline_advisory_locks(monkeypatch: pytest.MonkeyPatch) -> FakeAdvisoryLocks:
    """A preset create claims its name under the fleet-wide advisory lock, which opens a
    Postgres of its OWN (a dedicated one-shot pool, not the store's), so an offline test
    that drives a create with the database configured would reach a real Postgres it never
    provided. Point the lock's ``pinned_connection`` seam at in-process locks with the same
    per-key exclusion; a suite that asserts contention re-patches this seam with its own
    fresh fake, and the real-Postgres suites restore the genuine one.

    The lock resolves its DSN before it dials, so a host is needed even for the fake — set
    a non-dialable one only when the environment names none, leaving a real-Postgres run's
    own host alone."""
    if not os.environ.get("TAI_DATABASE_DEFAULT_PG_HOST"):
        monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "offline.invalid")
    locks = FakeAdvisoryLocks()
    monkeypatch.setattr(db_locks, "pinned_connection", locks.pinned_connection)
    return locks


@pytest.fixture(autouse=True)
def _offline_tool_meta_store(monkeypatch: pytest.MonkeyPatch) -> FakeToolMetaPg:
    """The preset create/delete/rename ops each touch the tool-metadata overlay store
    (a stale-row clear on create, a delete on delete, a re-key on rename) through the
    store's own pooled ``client_ctx``, so an offline test that drives a preset op would
    otherwise open a real Postgres for the overlay and hang on the connection timeout.
    Fake the store's seam with the stateful in-memory ``FakeToolMetaPg`` so the real
    overlay-store code runs against it and returns instantly. The tool-meta store's own
    suite re-patches this seam with its own fresh fake to assert the overlay behavior."""
    fake = FakeToolMetaPg()
    monkeypatch.setattr(tool_meta_store, "client_ctx", make_pg_ctx(fake))
    return fake


@pytest.fixture(autouse=True)
def _offline_states_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The jq library holds the attached templates' programs, so the first jq program an app runs reads the
    attachments through the states store's own pooled ``client_ctx`` whenever its database is configured. An
    offline test that evaluates one would otherwise open a real Postgres it never provided. Fake the store's
    seam with an empty in-memory Postgres; a suite of the states store re-patches it with its own fake.

    Under the live Postgres ``TAI42_SKELETON_REAL_PG`` gives this stands down, so the
    ``integration`` suite drives the genuine store."""
    if real_pg_given():
        return
    serve_empty_states_store(monkeypatch)


@pytest.fixture(autouse=True)
def _offline_jq_library_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """No jq library file is uploaded: the first jq program an app runs would otherwise read the files' rows
    through a real Postgres whenever the skeleton database is configured. A suite that stores one installs rows
    of its own. Under the live Postgres ``TAI42_SKELETON_REAL_PG`` gives this stands down."""
    if real_pg_given():
        return
    install_library_rows(monkeypatch)


@pytest.fixture(autouse=True)
def _offline_run_index_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runs-index chokepoint writes a ``run_index`` row around every outermost
    registered-preset dispatch through the store's own pooled ``client_ctx`` whenever
    the skeleton database is configured, so an offline app-boot test that runs a preset
    tool with the database configured would otherwise open a real Postgres for the index
    and block on the connection timeout. Fake the store's seam with the stateful
    in-memory ``FakeRunIndexPg`` so the real chokepoint code runs against it and returns
    instantly. The runs-index store's own suite re-patches this seam with its own fresh
    fake to assert the index behavior.

    Under the live Postgres ``TAI42_SKELETON_REAL_PG`` gives this stands
    down: the ``integration`` suite drives the genuine store against the operator-provided
    TAI_DATABASE_DEFAULT_PG_*, where the ``run_index`` CHECK constraint and COALESCE
    write rules must fire — a fake would mask them."""
    if real_pg_given():
        return
    fake = FakeRunIndexPg()

    monkeypatch.setattr(runs_store, "client_ctx", client_ctx_yielding(fake))


@pytest.fixture(autouse=True)
def _offline_access_control_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """An access-control-enabled boot with the skeleton database configured audits the route
    table (``check_route_rows_canonical``) through the policy store's own pooled
    ``client_ctx`` and seeds the deployment's own principal, whose policy write bumps the
    policy version on the access-control Redis; an offline app-boot test would otherwise open
    a real Postgres and Redis. Fake the store's seam with an empty in-memory
    ``FakeAccessControlPg`` and the policy-version counter's with an in-memory Redis so the
    real audit and seed run against them; the access-control suites re-patch these seams with
    their own fakes. Stands down under the live Postgres
    ``TAI42_SKELETON_REAL_PG`` gives."""
    if real_pg_given():
        return
    install_access_control_pg(monkeypatch, FakeAccessControlPg())
    monkeypatch.setattr(policy_version, "client_ctx", client_ctx_yielding(AccessControlRedis(strings={})))


class _ProbeRedis:
    """A plain-Redis stand-in: ``HGETALL`` on the probe key answers ``{}``, so the
    identity provider's ``healthcheck()`` passes without a real Redis; ``SET NX`` reports
    a win so the setup auto-token fix passes too."""

    async def hgetall(self, key: str) -> dict[str, str]:
        return {}

    async def set(self, key: str, value: str, *, nx: bool = False, **_: object) -> bool:
        return True


@pytest.fixture(autouse=True)
def _ensure_redis_identity_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The test-side sane default for the extracted identity provider.

    The skeleton ships NO concrete identity provider — a deployment names one in its
    manifest ``lifecycle_modules``, which ``start()`` imports. Tests that don't boot a
    full app (adapter / router / management coverage) still resolve the default
    ``"redis"`` provider through the module-level registry. An app-boot test's
    ``start()`` calls ``reset_registry()`` and then re-registers from the manifest, so
    a minimal test manifest that omits the identity plugin would leave the registry
    empty — and the AC-enabled startup probe (``probe_identity_provider``) would fail
    to resolve the active provider. Emulate a manifest that lists the plugin and no
    other provider: each test starts on an identity registry holding ``"redis"`` alone
    and an empty accounts registry, whatever providers other imports in the process
    registered (each registry runs the test fresh, and the process's own registrations
    come back after it), AND the default is kept registered across ``start()``'s
    registry reset."""
    from tai42_identity_redis.redis_api_key_provider import RedisApiKeyProvider
    from tai42_kit.access_control import registry
    from tai42_kit.accounts import registry as accounts_registry

    with registry.registrations_fresh(), accounts_registry.registrations_fresh():
        keep_identity_provider_registered(monkeypatch, DEFAULT_IDENTITY_PROVIDER, RedisApiKeyProvider)
        yield


@pytest.fixture(autouse=True)
def _identity_probe_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The access-control startup probe runs whenever access control is enabled (the
    default). This offline suite has no real Redis, so point the provider's client
    seam at a plain-Redis fake — the real probe wiring runs and passes.
    ``probe_identity_provider`` awaits the active provider's ``healthcheck()``, which
    reaches Redis through the plugin's own ``client_ctx``, so patch that seam. The
    probe's own tests re-patch it to drive the failure branches."""
    import tai42_identity_redis.redis_api_key_provider as redis_provider

    probe_client_ctx = client_ctx_yielding(_ProbeRedis())
    monkeypatch.setattr(redis_provider, "client_ctx", probe_client_ctx)
    # The setup-token fix (``ensure_setup_token``) runs on the same AC-enabled boot and
    # opens the AC Redis through its OWN ``client_ctx`` for the SET NX; point that seam at
    # the same fake so an offline boot fixes the token without a real Redis.
    import tai42_skeleton.access_control.setup_gate as setup_gate

    monkeypatch.setattr(setup_gate, "client_ctx", probe_client_ctx)


@pytest.fixture
def preset_manager_restored():
    """Snapshot and restore the process-global preset manager around a test.

    ``app.preset_manager`` outlives every ``app_context`` a test opens, so a preset one
    test registers stays registered for the rest of the session: a later suite
    registering the same name raises ``PresetExistsError``, and a spec whose base tool
    the earlier suite's registry teardown removed is advertised but unresolvable. Any
    test that registers a preset takes this."""
    from tai42_skeleton.app.instance import app

    bound = dict(app.preset_manager._bound)
    conflicts = dict(app.preset_manager._conflicted._conflicts)
    try:
        yield app.preset_manager
    finally:
        app.preset_manager._bound = bound
        app.preset_manager._conflicted._conflicts = conflicts


@pytest.fixture
def unbound_with_registries_restored():
    """Restore the process-global operation and route registries after the test, which runs with no app bound.

    An app left bound reports ``effective_routers`` as its own router alone, pinning every later
    ``load_*_routes()`` in the process to the registry restored here."""
    from tai42_skeleton.app.route_registry import route_registry
    from tai42_skeleton.operations.registry import operation_registry

    routes_snapshot = dict(route_registry._routes)
    with operation_registry.registrations_kept():
        try:
            yield
        finally:
            route_registry._routes = routes_snapshot


@pytest.fixture
def root_logger_restored():
    """Snapshot the root logger and restore it afterwards. Code under test may run
    ``setup_logging`` / ``apply_logging_settings`` (both ``force=True``), which
    replace the root logger's handlers and level; the restore keeps a failing
    assertion from leaking that mutation into later tests. The teardown also drops
    the settings caches, so a test's monkeypatched ``TAI_LOG_LEVEL`` never survives
    into a later test's ``logging_settings()`` read."""
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    try:
        yield root
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        reset_all_settings()


@pytest.fixture
def logs_unreported(caplog: pytest.LogCaptureFixture) -> None:
    """Nothing is logged while the test runs, so its report carries no log."""
    caplog.set_level(logging.CRITICAL + 1)


# The deployment a test runs as, entered before its fixtures and left after their finalizers.
_TEST_DEPLOYMENT = pytest.StashKey[ExitStack]()


def pytest_runtest_setup(item: pytest.Item) -> None:
    # Restore the states package's submodules to their canonical objects before every test, so
    # an orphaned re-import left by an earlier suite's reload exercise cannot answer the states
    # feature gate (which resolves through the parent package). Runs before the item's fixtures.
    restore_states_module_identity()
    deployment = item.stash[_TEST_DEPLOYMENT] = ExitStack()
    deployment.enter_context(shut_out_host_database_and_env_file())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    try:
        return (yield)
    finally:
        deployment = item.stash.get(_TEST_DEPLOYMENT, None)
        if deployment is not None:
            deployment.close()


@pytest.fixture
def files_extra_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment without the ``files`` extra: ``import magika`` raises and the classifier module re-imports."""
    monkeypatch.setitem(sys.modules, "magika", None)
    monkeypatch.delitem(sys.modules, "tai42_skeleton.template.file_loading", raising=False)


__all__ = ["integration_test_releases_its_loop", "loop_resources_released"]
