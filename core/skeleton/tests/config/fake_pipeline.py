"""Shared fakes and helpers for the :class:`~tai42_skeleton.config.service.service.ConfigService`
pipeline oracles — an in-memory config store (the transactional seams), a fake reload admin
and the failure a reload raises when its epoch build is discarded,
a recording worker bus, a bus whose siblings report a moved env (and a forked job child's),
recording live-surface checks, the service wiring helper, and the oauth / none connector
descriptors the stickiness tests drive."""

from __future__ import annotations

import copy
import os
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

import pytest

from tai42_skeleton.app.bus.models import (
    FleetResult,
    LocalApplyResult,
    OpOutcome,
    WorkerIdentity,
    WorkerKind,
    WorkerResult,
    WorkerRow,
)
from tai42_skeleton.app.bus.ops import FleetOp, fleet_op_wire
from tai42_skeleton.app.recycle import RECYCLED, FreshLife, RecycleError, RecycleReport, RecycleRow, orchestrate_recycle
from tai42_skeleton.config.deployment_env import published_deployment_keys, published_env_readers
from tai42_skeleton.config.recycle_policy import RecycleDecision
from tai42_skeleton.config.service.resolution import _environ
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.manifest.curated_operation import CuratedOperation
from tai42_skeleton.operations.projection import refuse_curation_naming_no_face
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError

from .._fakes.bus import FakeBus, GracefulExit, _row
from .._fakes.rebuild import empty_manifest
from .._writer_exit_edge import admit_change

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence

    from tai42_contract.manifest import ApiToolsConfig, ExtensionElement
    from tai42_kit.settings import EnvReader

    from tai42_skeleton.config.deployment_env import DeploymentOwnership
    from tai42_skeleton.config.file_manager import FileConfigManager
    from tai42_skeleton.config.service.results import _LiveSurfaceChecks
    from tai42_skeleton.manifest import Manifest


class FakeLiveSurfaceChecks:
    """Recording ``live_surface_checks``: serves ``served`` and keeps every ``(tool, combo, base)`` it is handed.

    ``served`` is what :meth:`served_bases` lists, read through the attribute on every call so a
    test can change it mid-write. With ``refuse`` set, a combo carrying that value anywhere in an
    element's settings is refused with :class:`ExtensionComboRefusedError` naming the extension
    and the tool. ``faces`` are the operation faces an ``api_tools`` curation is checked against.
    ``holders`` is who holds each taken name.
    """

    def __init__(
        self,
        *,
        refuse: object = None,
        served: Mapping[str, Any] | None = None,
        faces: frozenset[str] = frozenset(),
        holders: Mapping[str, str] | None = None,
    ) -> None:
        self.refuse = refuse
        self.served: Mapping[str, Any] = dict(served or {})
        self.faces = faces
        self.holders: Mapping[str, str] = dict(holders or {})
        self.calls: list[tuple[str, list[ExtensionElement], Any]] = []

    async def served_bases(self) -> Mapping[str, Any]:
        return dict(self.served)

    def check_combo(self, tool: str, combo: Sequence[ExtensionElement], *, base: Any) -> None:
        self.calls.append((tool, copy.deepcopy(list(combo)), base))
        if self.refuse is None:
            return
        for element in combo:
            if isinstance(element, dict) and self.refuse in element["config"].values():
                raise ExtensionComboRefusedError(f"extension '{element['name']}' on tool '{tool}' cannot bind: refused")

    def check_curation(self, config: ApiToolsConfig) -> None:
        refuse_curation_naming_no_face(config, self.faces)

    def curated_operation(self, name: str, config: ApiToolsConfig) -> CuratedOperation | None:
        return CuratedOperation() if name in self.faces else None

    async def name_holder(self, name: str) -> str | None:
        return self.holders.get(name)


class FakeConfigStore:
    """A config manager whose transactional seams persist into an in-memory document.

    ``mutate_manifest`` runs the mutator on a fresh copy of the stored PRESERVED
    document and persists it only if the mutator returns without raising — so an
    aborting mutator leaves the store untouched, exactly like the real transaction.

    ``defaults`` is the template defaults manifest, handed out as it is held.

    ``exclusive_write`` is a conforming span: it holds ``span_lock`` from entry through exit,
    so no two spans over the store are held at once, whichever thread enters or exits; a test
    holds ``span_lock`` itself to stand for another process holding the span. ``events``
    records, in order, each read of the stored config, each persist, and each entry to and exit from the span. With
    ``refuse_exclusive`` set, entering the span raises it. With ``fail_exit`` set, the span's
    release raises it after ``span_lock`` is released, whether the body completed or raised, as
    a provider whose release cannot complete raises from the exit.
    """

    def __init__(
        self,
        *,
        manifest: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        refuse_exclusive: Exception | None = None,
        fail_exit: Exception | None = None,
        defaults: dict[str, Any] | None = None,
    ) -> None:
        self.defaults: dict[str, Any] = defaults if defaults is not None else {}
        self.manifest: dict[str, Any] = manifest if manifest is not None else {}
        self.env: dict[str, str] = env if env is not None else {}
        self.persisted: list[dict[str, Any]] = []
        self.env_writes: list[dict[str, str]] = []
        self.events: list[str] = []
        self.span_lock = threading.Lock()
        self._refuse_exclusive = refuse_exclusive
        self.fail_exit = fail_exit

    @contextmanager
    def exclusive_write(self) -> Iterator[None]:
        if self._refuse_exclusive is not None:
            raise self._refuse_exclusive
        try:
            with self.span_lock:
                self.events.append("exclusive_write:enter")
                try:
                    yield
                finally:
                    self.events.append("exclusive_write:exit")
        finally:
            if self.fail_exit is not None:
                raise self.fail_exit

    def mutate_manifest(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        document = copy.deepcopy(self.manifest)
        mutator(document)  # a raise here propagates before any persist
        self.manifest = document
        self.persisted.append(copy.deepcopy(document))
        self.events.append("mutate_manifest")
        return document

    def replace_manifest(self, document: dict[str, Any]) -> dict[str, Any]:
        self.manifest = copy.deepcopy(document)
        self.persisted.append(copy.deepcopy(document))
        self.events.append("replace_manifest")
        return self.manifest

    def write_env(self, config: dict[str, str]) -> None:
        self.env_writes.append(dict(config))
        self.env = {**self.env, **config}
        self.events.append("write_env")

    def replace_env(self, config: dict[str, str]) -> None:
        # Whole-map replace: a key absent from ``config`` is deleted; empties filtered.
        self.env_writes.append(dict(config))
        self.env = {key: value for key, value in config.items() if value != ""}
        self.events.append("replace_env")

    def read_env(self) -> dict[str, str]:
        self.events.append("read_env")
        return dict(self.env)

    def read_manifest_preserved(self) -> dict[str, Any]:
        self.events.append("read_manifest_preserved")
        return copy.deepcopy(self.manifest)

    def read_defaults_manifest_preserved(self) -> dict[str, Any]:
        return self.defaults


class RetryingConfigStore(FakeConfigStore):
    """A store that re-runs the mutator (as an external store's optimistic-concurrency retry does)
    before persisting, so a test can prove the guarded mutator is re-runnable."""

    def mutate_manifest(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        # First attempt is discarded (a simulated conflict); the second is persisted.
        mutator(copy.deepcopy(self.manifest))
        return super().mutate_manifest(mutator)


async def run_store_steps(
    persist: Callable[[], object] | None,
    settled: Callable[[], Awaitable[None]] | None,
    steps: list[str] | None = None,
) -> None:
    """What a reload runs of a write over its proven build: the store call, the swap, then ``settled``."""
    steps = [] if steps is None else steps
    if persist is not None:
        steps.append("persist")
        try:
            persist()
        except BaseException:
            steps.append("discard")
            raise
    steps.append("swap")
    if settled is not None:
        await settled()
        steps.append("release")


class FakeReloadAdmin:
    """Reloads nothing: ``reload_config`` is the reload from the store, ``reload_from`` the build of a write.

    ``during_reload`` runs inside either, so a test can age the fleet the way a slow reimporting
    reload does — the window the op-start membership snapshot exists to cover — or read what is
    stored at build time. ``raise_reload`` fails either; ``calls`` counts both. ``build`` stands in
    for the build and is awaited with what ``reload_from`` was handed. ``last_env`` and
    ``last_manifest`` are the last build's env and the manifest it read under that env. ``steps``
    records what ``reload_from`` ran, in order; ``raise_retire`` fails its last one, once the write is
    stored, and ``during_retire`` is awaited in it."""

    def __init__(
        self,
        *,
        result: dict[str, Any] | None = None,
        raise_reload: Exception | None = None,
        during_reload: Callable[[], None] | None = None,
        served: dict[str, list[str]] | None = None,
        raise_listing: Exception | None = None,
        build: Callable[..., Awaitable[object]] | None = None,
        raise_retire: Exception | None = None,
        during_retire: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self.build = build
        self.steps: list[str] = []
        self._raise_retire = raise_retire
        self._during_retire = during_retire
        self.last_env: dict[str, str] | None = None
        self.last_manifest: Manifest | None = None
        self._result = result if result is not None else {"status": "ok", "env_keys": 0, "awaiting_respawn": []}
        self._raise = raise_reload
        self._during_reload = during_reload
        self._served = served if served is not None else {}
        self._raise_listing = raise_listing
        self.calls = 0
        self.listed: list[str] = []

    async def reload_from(
        self,
        env: Mapping[str, str],
        read_manifest: Callable[[], Manifest],
        *,
        ownership: DeploymentOwnership,
        persist: Callable[[], object] | None = None,
        settled: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        self.last_env = dict(env)
        with _environ({**os.environ, **env}, stored_env_file=None):
            self.last_manifest = read_manifest()
        if self.build is not None:
            await self.build(dict(env), ownership=ownership, read_manifest=read_manifest)
        result = await self.reload_config()
        self.steps.append("build")
        await run_store_steps(persist, settled, self.steps)
        self.steps.append("retire")
        if self._during_retire is not None:
            await self._during_retire()
        if self._raise_retire is not None:
            raise self._raise_retire
        return result

    async def reload_config(self) -> dict[str, Any]:
        self.calls += 1
        if self._during_reload is not None:
            self._during_reload()
        if self._raise is not None:
            raise self._raise
        return self._result

    async def served_mcp_names(self, config: Any) -> list[str]:
        """The scripted served names of ``config.title``'s server; ``raise_listing`` fails the listing."""
        self.listed.append(config.title)
        if self._raise_listing is not None:
            raise self._raise_listing
        return list(self._served.get(config.title, []))


class RecordingBus(GracefulExit):
    """A worker bus that records each publish and returns a crafted fleet report.

    ``remote_outcome`` shapes the report of a configured remote origin (``applied`` for
    a converged fleet, ``missing`` for an unconfirmed one); ``reachable=False`` returns
    the bus-unreachable shape (no origin list, only an error). ``publish_error`` makes
    ``publish`` RAISE that exception after recording the call — a non-transport
    broadcast fault (e.g. a redis ``ResponseError``) that the bus does not fold into a
    returned bus-unreachable report.

    ``live`` is the mutable census behind ``census`` and ``expected_at_start``: dropping a name
    from it mid-apply is a worker's presence fading, and ``census_error`` makes every census
    read raise (a test arms it once the fleet's ownership was read, so the op-start census
    fails). ``remote_payload`` is the reload payload each remote states (a clean reload's
    ``{"awaiting_respawn": []}`` by default). Each publish's snapshot is recorded in
    ``expected_at_start_calls``, separately from the ``publish_calls`` triples.

    ``census`` returns a ready row per worker: this process's, publishing its own deployment
    names, then one per remote, publishing none. Every row names this process's env-reader
    digest, as siblings running the same build do, and ``env_readers`` answers with this
    process's own body."""

    heartbeat_ttl = 15.0

    def __init__(
        self,
        *,
        remotes: list[str] | None = None,
        remote_outcome: OpOutcome = OpOutcome.applied,
        reachable: bool = True,
        error: str | None = None,
        publish_error: Exception | None = None,
        census_error: Exception | None = None,
        remote_payload: dict[str, Any] | None = None,
    ) -> None:
        self.identity = WorkerIdentity(name="serve-test", kind=WorkerKind.serve, pid=1, generation=1)
        self.member_identity = self.identity
        self._remotes = remotes or []
        self._remote_outcome = remote_outcome
        self._reachable = reachable
        self._error = error
        self._publish_error = publish_error
        self.census_error = census_error
        self._remote_payload = {"awaiting_respawn": []} if remote_payload is None else remote_payload
        self.live = set(self._remotes)
        self.publish_calls: list[tuple[dict[str, Any], list[str] | None, LocalApplyResult | None]] = []
        self.expected_at_start_calls: list[dict[str, int] | None] = []
        super().__init__()

    async def expected_at_start(self) -> dict[str, int]:
        if self.census_error is not None:
            raise self.census_error
        return dict.fromkeys(sorted(self.live), 1)

    async def census(self) -> list[WorkerRow]:
        if self.census_error is not None:
            raise self.census_error
        digest = published_env_readers().digest
        own = _row(self.identity.name, self.identity.kind, pid=1, generation=1, pttl_ms=15000)
        own.deployment_keys = list(published_deployment_keys())
        remotes = [_row(name, WorkerKind.serve, pid=2, generation=1, pttl_ms=15000) for name in sorted(self.live)]
        for row in (own, *remotes):
            row.env_readers = digest
        return [own, *remotes]

    def expected_from_census(self, rows: Sequence[WorkerRow]) -> dict[str, int]:
        return {row.name: row.generation for row in rows if row.name != self.identity.name}

    async def env_readers(self, digests: Sequence[str]) -> dict[str, tuple[EnvReader, ...]]:
        own = published_env_readers()
        return {own.digest: own.readers} if own.digest in digests else {}

    async def publish(
        self,
        op: FleetOp,
        targets: list[str] | None,
        local: LocalApplyResult | None,
        *,
        expected_at_start: dict[str, int] | None = None,
    ) -> FleetResult:
        # Recorded as the wire dict the real bus publishes.
        self.publish_calls.append((fleet_op_wire(op), targets, local))
        self.expected_at_start_calls.append(expected_at_start)
        if self._publish_error is not None:
            raise self._publish_error
        if not self._reachable:
            return FleetResult(op=op.op, reachable=False, error=self._error)
        results: list[WorkerResult] = []
        if local is not None:
            results.append(
                WorkerResult(name=self.identity.name, outcome=local.outcome, payload=local.payload, error=local.error)
            )
        for remote in self._remotes:
            payload = dict(self._remote_payload) if self._remote_outcome is OpOutcome.applied else None
            results.append(WorkerResult(name=remote, outcome=self._remote_outcome, detail="crafted", payload=payload))
        return FleetResult(op=op.op, results=results)


class MovedBus(FakeBus):
    """A fake bus whose every sibling answers the reload with ``moved``, the report of an env that moved."""

    def __init__(self, moved: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        for name in kwargs.get("remotes") or []:
            self.remote_payloads[name] = dict(moved)


class ForkChildBus(MovedBus):
    """A forked job child's bus: a non-member acting for its member parent ``backend-1``.

    The census carries the member parent and a serve sibling, never the child; the parent
    answers the published reload as a sibling, stating ``moved`` as every reload does.
    """

    def __init__(self, moved: dict[str, Any]) -> None:
        super().__init__(moved, origin="backend-1/fork-7", remotes=["backend-1", "serve-1"])
        self._identity = WorkerIdentity(
            name="backend-1/fork-7", kind=WorkerKind.backend, pid=7, generation=0, member=False
        )
        self._member = WorkerIdentity(name="backend-1", kind=WorkerKind.backend, pid=1, generation=3)

    async def census(self) -> list[WorkerRow]:
        rows = await super().census()
        return [rows[1].model_copy(update={"kind": WorkerKind.backend, "generation": 3}), rows[2]]


def _service(
    store: FakeConfigStore | FileConfigManager,
    *,
    admin: Any = None,
    bus: Any = None,
    orchestrate: Callable[..., Awaitable[RecycleReport]] = orchestrate_recycle,
    live_surface_checks: _LiveSurfaceChecks | None = None,
) -> tuple[ConfigService, Any, Any]:
    """The config service over ``store``.

    Its change is admitted by the stand-in writer-exit edge when one is open (:func:`admit_change`).
    """
    admin = admin or FakeReloadAdmin()
    bus = bus or RecordingBus()
    admit_change(bus)
    service = ConfigService(
        config_manager=store,
        admin=admin,
        bus=cast("Any", bus),
        live_surface_checks=live_surface_checks or FakeLiveSurfaceChecks(),
        orchestrate=orchestrate,
    )
    return service, admin, bus


async def discarded_build_failure(error: Exception) -> Exception:
    """``error`` as a reload raises it when its epoch build fails and is discarded before the swap.

    Marked by the discard and stated as the reload states it: the recycle-class drift measured
    after the discard (:func:`~tai42_skeleton.app.discarded_build.state_discarded_build`).
    """
    from tai42_skeleton.app.discarded_build import state_discarded_build
    from tai42_skeleton.app.epoch_build import build_and_discard_epoch
    from tai42_skeleton.app.lifecycle.config_reload import awaiting_respawn
    from tai42_skeleton.config.deployment_env import DeploymentOwnership

    async def _rebuild(_epoch: Any, _manifest: Any) -> None:
        raise error

    async def _no_serving_app(_epoch: Any) -> Any:
        raise AssertionError("a failed rebuild builds no serving app")

    with pytest.raises(type(error)) as raised:
        await build_and_discard_epoch(
            {},
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
            rebuild=_rebuild,
            build_serving_app=_no_serving_app,
        )
    state_discarded_build(raised.value, awaiting_respawn())
    return raised.value


def _orchestrate_spy(
    report: RecycleReport | None = None,
    *,
    raises: RecycleError | None = None,
) -> tuple[Callable[..., Awaitable[RecycleReport]], dict[str, Any]]:
    """An ``orchestrate`` seam that records its kwargs and returns a crafted report, or
    raises ``raises`` (the roll stopping)."""
    seen: dict[str, Any] = {}

    async def spy(
        bus: Any,
        *,
        decision: RecycleDecision,
        target_kinds: Any,
        applier_self_deferred: bool,
        step_timeout: float,
        expected: Any = None,
    ) -> RecycleReport:
        seen["expected"] = None if expected is None else dict(expected)
        seen["decision"] = decision
        seen["target_kinds"] = list(target_kinds)
        seen["applier_self_deferred"] = applier_self_deferred
        seen["step_timeout"] = step_timeout
        if raises is not None:
            raise raises
        out = report or RecycleReport(
            rows=[RecycleRow(name="serve-b", kind="serve", generation_before=1, status=RECYCLED)],
            fresh=[FreshLife(name="serve-b", kind="serve", generation=2)],
        )
        return out

    return spy, seen
