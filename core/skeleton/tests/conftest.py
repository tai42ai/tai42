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

# The manifest-driven suites name fixture packages by dotted path
# (``tests.fixtures.dummy_agent``, ``tests.app._fixtures.extended_tools``) that the app's
# own importer resolves through ``importlib`` and, on reload, pops from
# ``sys.modules`` to re-import. Under ``--import-mode=importlib`` pytest never puts
# the package root on ``sys.path``, so a popped ``tests.*`` module would be
# unfindable. Anchor ``tests`` as a discoverable namespace package by putting the
# package root on ``sys.path`` — the implicit prepend-mode behavior, made explicit.
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.states import StateContext
from tai42_kit.clients.base import advance_client_epoch
from tai42_kit.doors import register_door
from tai42_kit.settings import reset_all_settings, unbind_respawn_class_env

import tai42_skeleton.channels.notifications_sink as notifications_sink
import tai42_skeleton.connectors.store.catalog_store as catalog_store
import tai42_skeleton.db.boot_gate as boot_gate
import tai42_skeleton.db.locks as db_locks
import tai42_skeleton.marketplace.environments.boot_verification as boot_verification
import tai42_skeleton.runs.store as runs_store
import tai42_skeleton.states.db as states_db
import tai42_skeleton.tool_meta.store as tool_meta_store
import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.app.bus import WorkerKind
from tai42_skeleton.app.core_doors import declare_core_doors
from tai42_skeleton.app.lifecycle.lifespan import LifespanMixin
from tai42_skeleton.app.writer_exit import WriterExitScope
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL
from tai42_skeleton.config.deployment_env import capture_deployment_env, reset_deployment_env
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.runs.chokepoint import RunRecord
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools import dispatch_scope as dispatch_scope_module

from ._fakes.advisory_locks import FakeAdvisoryLocks
from ._fakes.bus import FakeBus
from ._fakes.hook_runs import HookRunsHarness, fresh_runtime
from ._fakes.interactions_redis import FakeRedis
from ._fakes.ownership_check import admit_every_use, every_registered_preset
from ._fakes.person_limits import MemoryPersonLimits, install_person_limits
from ._module_identity import restore_states_module_identity
from ._route_door import TEST_ROUTES_DOOR
from ._staged_generations import preserved_staged_generations
from ._writer_exit_edge import stand_in_edge
from .access_control.conftest import FakeAccessControlPg, install_access_control_pg
from .connectors.credential_path import owner_loop
from .runs.conftest import FakeRunIndexPg
from .tool_meta.conftest import FakeToolMetaPg, make_pg_ctx
from .versioning.conftest import FakeVersioningPg

# The boot's declaring step, before any test module imports a router naming one of these doors,
# and the door the suite's own routes register under.
declare_core_doors()
register_door(TEST_ROUTES_DOOR)


@pytest.fixture
def acting_deployment() -> Iterator[None]:
    """The deployment's own identity bound, as the guard binds it for every request with access control off."""
    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY

    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        yield


@pytest.fixture
def preset_use_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A preset dispatched or listed with no record its caller may use: the use check is not what the test proves."""
    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.assert_dispatch_usable", admit_every_use)
    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.usable_preset_names", every_registered_preset)


@pytest.fixture
def as_the_platform() -> Iterator[None]:
    """The test's dispatches run as the platform acting for itself: what a tool does is tested, not who runs it."""
    with execution_identity_scope(INTERNAL_PRINCIPAL):
        yield


@pytest.fixture
def a_logged_in_caller() -> Iterator[None]:
    """The request's caller is logged in, its id bound as the guard binds it: a door deciding on it admits it."""
    token = set_request_user_id("alice")
    try:
        yield
    finally:
        reset_request_user_id(token)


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
    """The test's own loop, bound as the serving loop by the built app."""
    from tai42_skeleton.app import instance

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(instance, "_app", SimpleNamespace(serving_loop=lambda: loop))
    return loop


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def sink_redis(monkeypatch: pytest.MonkeyPatch, fake_redis: FakeRedis) -> FakeRedis:
    """The in-app notifications feed on ``fake_redis``, its interactions store configured so the
    feed write's OFF guard passes (only that gate reads the env; the fake connection stands in)."""
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")

    @asynccontextmanager
    async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield fake_redis

    monkeypatch.setattr(notifications_sink, "client_ctx", _ctx)
    return fake_redis


@pytest.fixture
def admin_caller() -> Iterator[None]:
    """Bind an administrator account as the execution identity: every holder a gate or preview renders reads by name."""
    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import CallerIdentity

    admin = CallerIdentity(user_id="admin", principal="admin", is_admin=True, key_fingerprint="")
    with execution_identity_scope(admin):
        yield


@pytest.fixture
def fake_client_ctx(fake_redis: FakeRedis):
    """A drop-in for ``tai42_kit.clients.client_ctx`` that yields the shared fake
    for any client class, ignoring pool/fresh."""

    @asynccontextmanager
    async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield fake_redis

    return _ctx


@pytest.fixture
def serve_tools(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Make the process app's tool registry also serve the given names, for this test.

    A write door looks every tool name it stores up through ``instance.app.tools.has_tool``;
    a test whose door stores a name its fakes run calls ``serve_tools("name", ...)`` first.
    The full listing ``get_tools`` serves the same names.
    """
    from tai42_skeleton.app import instance

    tools = instance.build_app().tools
    real_get_tools = tools.get_tools
    real_has_tool = tools.has_tool
    served: dict[str, object] = {}

    async def _get_tools() -> dict[str, object]:
        return {**await real_get_tools(), **served}

    async def _has_tool(key: str) -> bool:
        return key in served or await real_has_tool(key)

    monkeypatch.setattr(tools, "get_tools", _get_tools)
    monkeypatch.setattr(tools, "has_tool", _has_tool)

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
    it is undone with the test."""
    with preserved_staged_generations():
        yield


# ``app_context`` as the app defines it: it joins the bus the boot manifest read built.
_APP_CONTEXT_REQUIRING_THE_BOOT_READ = LifespanMixin.app_context


@pytest.fixture(autouse=True)
def _bus_built_as_the_boot_read_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build the worker bus a test's ``app_context`` joins, as the boot manifest read does, when nothing built one.

    A serving entrypoint enters ``app_context`` after ``read_boot_manifest``, which builds the
    process's one bus. Most tests enter the lifespan directly, so an app with no bus gets the
    one ``_build_bus`` makes for a serve worker, and loses it again when the lifespan exits; a
    bus the test placed itself stays. ``app_context_requiring_the_boot_read`` turns this off.
    """
    real = _APP_CONTEXT_REQUIRING_THE_BOOT_READ

    @asynccontextmanager
    async def app_context(self: Any, manifest: Any) -> AsyncIterator[Any]:
        built = self._bus is None
        if built:
            self._bus = self._build_bus(WorkerKind.serve)
        try:
            async with real(self, manifest) as entered:
                yield entered
        finally:
            if built:
                self._bus = None

    monkeypatch.setattr(LifespanMixin, "app_context", app_context)


@pytest.fixture
def app_context_requiring_the_boot_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """``app_context`` as the app defines it: entering without the bus the boot manifest read builds raises."""
    monkeypatch.setattr(LifespanMixin, "app_context", _APP_CONTEXT_REQUIRING_THE_BOOT_READ)


@pytest.fixture(autouse=True)
def _stored_file_records_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the stored files' ownership records in memory, empty: a test stages each stored file it reads.

    The suite's skeleton database names no reachable host, so every read of the records would
    fail on the network; a test of the records' Postgres store installs its own.
    """
    from tests._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership

    install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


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
    the test captures again (``tests._helpers.recapture_deployment_env``).
    """
    reset_deployment_env()
    capture_deployment_env()
    yield
    reset_deployment_env()


@pytest.fixture(autouse=True)
def _respawn_class_env_unbound() -> Iterator[None]:
    """Leave the kit's bound respawn-class env unbound after each test.

    A test that runs the boot env bridge binds every registered respawn-class setting to its
    env; without a lifespan teardown that binding would outlive the test and judge the next
    test's reloads against this test's env.
    """
    yield
    unbind_respawn_class_env()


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


@pytest.fixture
def streamable_http_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record the streamable-http transport at its default ``/mcp`` path, as a served app does.

    The control-plane prefix set (``RouteRegistry.control_plane_prefixes``) is ``/api`` plus
    the recorded transport path, so a test of the ``/mcp`` exclusion records the transport
    the way ``http_app`` does instead of depending on an app an earlier test happened to
    build in the same worker. The process registry's records are restored afterwards.
    """
    from tai42_skeleton.app.route_registry import route_registry
    from tai42_skeleton.app.serving_core import record_streamable_http_surface

    monkeypatch.setattr(route_registry, "_routes", dict(route_registry._routes))
    monkeypatch.setattr(route_registry, "_control_plane_mount", route_registry._control_plane_mount)
    record_streamable_http_surface("/mcp", stateless=False)


@pytest.fixture(autouse=True, scope="session")
def _load_full_route_universe():
    """Load the whole offline route universe once per worker, before any test boots an app.

    ``load_api_routes`` / ``load_all_routes`` return ``route_registry.routes()`` — the
    process-wide dedup map of every registered route. The shared importer fills that map
    from the WHOLE ``tai42_skeleton.routers`` package in an unbound/offline process, but
    a STARTED app narrows the import to its manifest's effective router set. The process
    app is a singleton whose ``_manifest`` a boot sets and never clears, and the test
    conftests bind that singleton onto ``tai42_app`` at import time, so a test that boots
    a narrow manifest leaves the singleton answering a narrowed effective set. A later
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
    from tai42_contract.app import tai42_app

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
    unpredictable order within one process."""
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.fixture(autouse=True)
def _offline_connector_categories(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield _FakePool()

    monkeypatch.setattr(catalog_store, "client_ctx", fake_client_ctx)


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
def _offline_versioned_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The versioned-document store's boot handlers (role seeding, preset
    rehydration) open Postgres through the store's own pooled ``client_ctx`` whenever
    the skeleton database is configured. An offline app-boot test that configures the
    database (to turn another feature ON) would otherwise have those handlers reach a
    real Postgres. Fake the store's seam with the stateful in-memory ``FakeVersioningPg``
    so the boot handlers run against it and return instantly. The versioning/preset
    suites re-patch this seam with their own fresh fake to assert store behavior."""
    fake = FakeVersioningPg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield fake

    monkeypatch.setattr(versioning_store, "client_ctx", fake_client_ctx)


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
def _offline_tool_meta_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The preset create/delete/rename ops each touch the tool-metadata overlay store
    (a stale-row clear on create, a delete on delete, a re-key on rename) through the
    store's own pooled ``client_ctx``, so an offline test that drives a preset op would
    otherwise open a real Postgres for the overlay and hang on the connection timeout.
    Fake the store's seam with the stateful in-memory ``FakeToolMetaPg`` so the real
    overlay-store code runs against it and returns instantly. The tool-meta store's own
    suite re-patches this seam with its own fresh fake to assert the overlay behavior."""
    monkeypatch.setattr(tool_meta_store, "client_ctx", make_pg_ctx(FakeToolMetaPg()))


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

    Under the real-Postgres integration opt-in (``TAI42_SKELETON_REAL_PG``) this stands
    down: the ``integration`` suite drives the genuine store against the operator-provided
    TAI_DATABASE_DEFAULT_PG_*, where the ``run_index`` CHECK constraint and COALESCE
    write rules must fire — a fake would mask them."""
    if os.environ.get("TAI42_SKELETON_REAL_PG") in ("1", "true", "True"):
        return
    fake = FakeRunIndexPg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield fake

    monkeypatch.setattr(runs_store, "client_ctx", fake_client_ctx)


@pytest.fixture(autouse=True)
def _offline_access_control_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """An access-control-enabled boot with the skeleton database configured audits the route
    table (``check_route_rows_canonical``) through the policy store's own pooled
    ``client_ctx``, so an offline app-boot test would otherwise open a real Postgres and fail
    on the non-dialable host. Fake the store's seam with an empty in-memory
    ``FakeAccessControlPg`` so the real audit runs against it; the access-control suites
    re-patch this seam with their own seeded fake. Stands down under the real-Postgres
    integration opt-in (``TAI42_SKELETON_REAL_PG``)."""
    if os.environ.get("TAI42_SKELETON_REAL_PG") in ("1", "true", "True"):
        return
    install_access_control_pg(monkeypatch, FakeAccessControlPg())


class _ProbeRedis:
    """A plain-Redis stand-in: ``HGETALL`` on the probe key answers ``{}``, so the
    identity provider's ``healthcheck()`` passes without a real Redis; ``SET NX`` reports
    a win so the setup auto-token fix passes too."""

    async def hgetall(self, key: str) -> dict[str, str]:
        return {}

    async def set(self, key: str, value: str, *, nx: bool = False, **_: object) -> bool:
        return True


@pytest.fixture(autouse=True)
def _ensure_redis_identity_provider(monkeypatch: pytest.MonkeyPatch) -> None:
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
    registered (each registry gets a fresh generation for the test, and the process's
    own comes back after it), AND ``start()``'s registry reset is wrapped so the default
    is re-registered after the clear (the reset still runs, so a manifest re-import's
    duplicate guard is unaffected). Suites that isolate the registry snapshot this
    baseline and restore it."""
    from tai42_identity_redis.redis_api_key_provider import RedisApiKeyProvider
    from tai42_kit.access_control import registry
    from tai42_kit.accounts import registry as accounts_registry
    from tai42_kit.registry.staged import StagedGeneration

    import tai42_skeleton.app.lifecycle as lifecycle

    monkeypatch.setattr(registry._PROVIDERS, "_generation", StagedGeneration(dict))
    monkeypatch.setattr(accounts_registry._PROVIDERS, "_generation", StagedGeneration(dict))

    def _ensure() -> None:
        # Guard/register against the WRITE TARGET (the staged generation during an epoch
        # build, else the committed map), so a reload's staged registry gets the default
        # even though the committed one already holds it.
        if "redis" not in registry.iter_identity_provider_names_staged():
            registry.register_identity_provider("redis", RedisApiKeyProvider)

    real_reset = lifecycle.reset_identity_registry

    def _reset_then_ensure() -> None:
        real_reset()
        _ensure()

    monkeypatch.setattr(lifecycle, "reset_identity_registry", _reset_then_ensure)
    _ensure()


@pytest.fixture(autouse=True)
def _identity_probe_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The access-control startup probe runs whenever access control is enabled (the
    default). This offline suite has no real Redis, so point the provider's client
    seam at a plain-Redis fake — the real probe wiring runs and passes.
    ``probe_identity_provider`` awaits the active provider's ``healthcheck()``, which
    reaches Redis through the plugin's own ``client_ctx``, so patch that seam. The
    probe's own tests re-patch it to drive the failure branches."""
    import tai42_identity_redis.redis_api_key_provider as redis_provider

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield _ProbeRedis()

    monkeypatch.setattr(redis_provider, "client_ctx", fake_client_ctx)
    # The setup-token fix (``ensure_setup_token``) runs on the same AC-enabled boot and
    # opens the AC Redis through its OWN ``client_ctx`` for the SET NX; point that seam at
    # the same fake so an offline boot fixes the token without a real Redis.
    import tai42_skeleton.access_control.setup_gate as setup_gate

    monkeypatch.setattr(setup_gate, "client_ctx", fake_client_ctx)


@pytest.fixture
def preset_manager_restored():
    """Snapshot and restore the process-global preset manager around a test.

    ``app.preset_manager`` outlives every ``app_context`` a test opens, so a preset one
    test registers stays registered for the rest of the session: a later suite
    registering the same name raises ``PresetExistsError``, and a spec whose base tool
    the earlier suite's registry teardown removed is advertised but unresolvable. Any
    test that registers a preset takes this."""
    from tai42_skeleton.app.instance import app

    specs = dict(app.preset_manager._specs)
    quarantine = dict(app.preset_manager._quarantine)
    try:
        yield app.preset_manager
    finally:
        app.preset_manager._specs = specs
        app.preset_manager._quarantine = quarantine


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


def pytest_runtest_setup(item: pytest.Item) -> None:
    # Restore the states package's submodules to their canonical objects before every test, so
    # an orphaned re-import left by an earlier suite's reload exercise cannot answer the states
    # feature gate (which resolves through the parent package). Runs before the item's fixtures.
    restore_states_module_identity()


@pytest.fixture
def files_extra_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment without the ``files`` extra: ``import magika`` raises and the classifier module re-imports."""
    monkeypatch.setitem(sys.modules, "magika", None)
    monkeypatch.delitem(sys.modules, "tai42_skeleton.template.file_loading", raising=False)
