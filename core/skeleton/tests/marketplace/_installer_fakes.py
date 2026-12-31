"""Recording fakes for the installer's step and unwind tests, wired into one :class:`Installer` by
:class:`Harness`.

Every collaborator is a recording fake (registry, pip runner, attribution store, config-mutation
pipeline, fleet lock, config manager), driven deterministically by a shared event log."""

from __future__ import annotations

import copy
import os
import shutil
import tempfile
import weakref
from collections.abc import Collection, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import Distribution
from pathlib import Path
from typing import Any, cast

import pytest
from tai42_contract.plugins import PluginSpec
from tai42_kit.utils.data import dump_manifest, parse_manifest_expanded
from tests._fakes.bus import FakeBus
from tests._fakes.plugin_environment_dists import lay_layer_requirements, lay_server_requirement

from tai42_skeleton.app.bus import FleetResult, OpOutcome, WorkerResult
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.config.service import ApplyResult, PersistedChange
from tai42_skeleton.config.service.results import BuiltGeneration
from tai42_skeleton.config.service.validation import validated_manifest
from tai42_skeleton.marketplace.environments import build as build_module
from tai42_skeleton.marketplace.environments.layout import EnvironmentDir, layer_dir, read_build_record, server_dir
from tai42_skeleton.marketplace.errors import (
    OperationInProgressError,
    PipFailedError,
)
from tai42_skeleton.marketplace.installer import Installer
from tai42_skeleton.marketplace.manifest_apply import Convergence
from tai42_skeleton.marketplace.store import InstallRecord
from tai42_skeleton.operations._broadcast import FleetBroadcastError


def tool_provides(module: str) -> list[dict[str, str]]:
    return [{"kind": "tool", "name": "gen-uuid", "module": module, "description": "d"}]


GH_ARTIFACT = "https://codeload.github.com/tai42ai/toolbox/tar.gz/refs/tags/v2.0.0"
GH_ARTIFACT_OLD = "https://codeload.github.com/tai42ai/toolbox/tar.gz/refs/tags/v1.0.0"


def assert_no_pip(h: Harness) -> None:
    assert h.pip.calls == []


def current_inputs(environment: EnvironmentDir) -> list[str] | None:
    """The ``<ref> <version>`` labels the build ``environment``'s ``current`` names was made from.

    ``None`` when the environment has no current build."""
    if not environment.current.is_symlink():
        return None
    record = read_build_record(environment.current)
    assert record is not None, f"{environment.current} names a build with no record"
    return [item.label() for item in record.inputs]


def layer_inputs(h: Harness) -> list[str] | None:
    """The plugins the harness's current plugin layer build was made from."""
    assert h.plugins_dir is not None
    return current_inputs(layer_dir(h.plugins_dir))


def layer_builds(h: Harness) -> list[str]:
    """The names of the builds the harness's plugin layer holds."""
    assert h.plugins_dir is not None
    return sorted(build.name for build in layer_dir(h.plugins_dir).builds.iterdir())


def server_inputs(h: Harness, package: str) -> list[str] | None:
    """The plugin the harness's current build of server package ``package`` was made from."""
    assert h.plugins_dir is not None
    return current_inputs(server_dir(h.plugins_dir, package))


def listed_versions(resolved: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The registry's version rows where the version ``resolved`` answers is the one published."""
    assert resolved is not None
    return [{"version": resolved["version"], "status": "published", "contract_range": resolved.get("contract_range")}]


class FakeRegistry:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.resolved: dict[str, Any] | None = None
        self.resolve_error: Exception | None = None
        self.resolve_calls: list[tuple[str, str, str | None]] = []
        # ref -> version rows (or an Exception to raise); a ref not named lists the version
        # ``resolved`` answers.
        self.versions_map: dict[str, Any] = {}

    async def resolve(self, ns: str, name: str, version: str | None = None) -> dict[str, Any]:
        self._events.append("registry:resolve")
        self.resolve_calls.append((ns, name, version))
        if self.resolve_error is not None:
            raise self.resolve_error
        assert self.resolved is not None
        return self.resolved

    async def versions(self, ns: str, name: str) -> list[dict[str, Any]]:
        self._events.append("registry:versions")
        ref = f"{ns}/{name}"
        if ref not in self.versions_map:
            return listed_versions(self.resolved)
        result = self.versions_map[ref]
        if isinstance(result, Exception):
            raise result
        return result


class FakePip:
    """Records each pip call's args and the env it ran with.

    A server build's call lays the package it pins into the venv, declaring the scripts
    ``console_scripts`` names for it: by default the server package :func:`make_spec` and
    :func:`mcp_server_item` describe, declaring ``srv-mcp``. ``server_files`` maps a server
    package to further files it installs. A layer build's call lays each pin ``layer_files``
    names: a distribution's name, then its version, then its site-relative files' text. Nothing
    else is installed.
    """

    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.calls: list[list[str]] = []
        self.envs: list[Mapping[str, str] | None] = []
        self.fail_on: set[int] = set()
        self.console_scripts: dict[str, list[str]] = {"tai42-toolbox": ["srv-mcp"]}
        self.server_files: dict[str, dict[str, str]] = {}
        self.layer_files: dict[str, dict[str, dict[str, str]]] = {}

    async def __call__(self, args: list[str], /, *, env: Mapping[str, str] | None = None) -> str:
        idx = len(self.calls)
        self.calls.append(args)
        self.envs.append(env)
        self._events.append("pip")
        if idx in self.fail_on:
            raise PipFailedError(args, 1, "pip boom")
        lay_server_requirement(args, self.console_scripts, self.server_files)
        lay_layer_requirements(args, self.layer_files)
        return "pip ok"


class FakeStore:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.rows: dict[str, InstallRecord] = {}
        self.record_calls: list[tuple] = []
        self.record_error: Exception | None = None
        self.delete_error: Exception | None = None

    async def get(self, ref: str) -> InstallRecord | None:
        self._events.append("store:get")
        return self.rows.get(ref)

    async def record(
        self,
        ref,
        version,
        source,
        repository_url,
        tag,
        artifact_ref,
        sha256,
        spec,
        *,
        contract_version,
        skeleton_version,
        route_mounts=None,
    ) -> None:
        self._events.append("store:record")
        self.record_calls.append(
            (
                ref,
                version,
                source,
                repository_url,
                tag,
                artifact_ref,
                sha256,
                spec,
                contract_version,
                skeleton_version,
                route_mounts or {},
            )
        )
        if self.record_error is not None:
            raise self.record_error
        self.rows[ref] = InstallRecord(
            ref=ref,
            version=version,
            source=source,
            repository_url=repository_url,
            tag=tag,
            artifact_ref=artifact_ref,
            sha256=sha256,
            spec=spec,
            contract_version=contract_version,
            skeleton_version=skeleton_version,
            route_mounts=route_mounts or {},
            installed_at=datetime.now(UTC),
        )

    async def restore(self, record: InstallRecord) -> None:
        self._events.append("store:restore")
        self.rows[record.ref] = record

    async def delete(self, ref: str) -> bool:
        self._events.append("store:delete")
        if self.delete_error is not None:
            raise self.delete_error
        return self.rows.pop(ref, None) is not None

    async def list_installed(self) -> list[InstallRecord]:
        return list(self.rows.values())

    def preload(
        self,
        spec: PluginSpec,
        *,
        version: str,
        source: str = "pypi",
        repository_url=None,
        tag=None,
        artifact_ref=None,
        sha256=None,
    ) -> None:
        self.rows[spec.ref] = InstallRecord(
            ref=spec.ref,
            version=version,
            source=source,
            repository_url=repository_url,
            tag=tag,
            artifact_ref=artifact_ref,
            sha256=sha256,
            spec=spec.model_dump(mode="json"),
            installed_at=datetime.now(UTC),
        )


class FakeCM:
    """The store behind the pipeline: ``_manifest`` is the persisted document. Writes never go
    through here — they cross the :class:`FakeConfigService` pipeline, which replaces ``_manifest``."""

    def __init__(self, events: list[str], manifest: dict[str, Any] | None = None) -> None:
        self._events = events
        self._manifest = manifest or {}

    def read_manifest(self) -> dict[str, Any]:
        self._events.append("cm:read")
        return copy.deepcopy(self._manifest)

    def read_manifest_preserved(self) -> dict[str, Any]:
        self._events.append("cm:read")
        return copy.deepcopy(self._manifest)


def _fleet_report() -> FleetResult:
    """The single-worker harness's broadcast: the busless bus's local-only report."""
    return FleetResult(op="reload_config", local_only=True, results=[])


def _unconfirmed_report() -> FleetResult:
    """A reload one sibling refused at its own build."""
    return FleetResult(op="reload_config", results=[WorkerResult(name="serve-2", outcome=OpOutcome.failed)])


def _unreachable_report() -> FleetResult:
    """The honest bus-unreachable report shape ConfigService now attaches when a
    broadcast raises after the persist committed — no origin list, only the error."""
    return FleetResult(op="reload_config", reachable=False, error="ResponseError: WRONGTYPE")


class FakeConfigService:
    """The manifest-mutation pipeline seam: records each apply and mutates the shared
    :class:`FakeCM`, standing in for :class:`ConfigService`.

    Like the real pipeline, ``apply_change`` validates the RESOLVED projection of the
    composed document BEFORE it persists — ``!ENV`` markers materialized through the
    same ``dump_manifest`` / ``parse_manifest_expanded`` round-trip — so a marker on a non-string
    manifest field validates against its resolved value, and a schema-invalid resolved
    compose raises a :class:`ManifestSchemaError` with nothing persisted. ``raise_on_validate``
    injects an invariant failure the pipeline would raise in that same gate (e.g. a
    backend-needs-bus refusal).

    ``refuse_build_on`` raises the :class:`UnstartableConfigError` of a config the server cannot
    start with, BEFORE the persist lands. ``fail_persist_on`` raises there too (a
    transaction/write failure — nothing persisted, no broadcast). ``fail_reload_on`` raises a
    :class:`FleetBroadcastError` AFTER the persist lands (the change committed, its broadcast
    went out and its propagation failed). ``fail_broadcast_on`` models the other post-persist
    outcome: the FLEET BROADCAST itself raised — ConfigService wraps that raw
    broadcast fault as a :class:`FleetBroadcastError` carrying the honest
    bus-unreachable report, so it too surfaces as a landed-but-propagation-failed
    change. ``unconfirmed_on`` answers a report in which a sibling did not apply the reload, nothing
    raised. Like the real pipeline, ``apply_change`` is ``converge(persist_change(...))``:
    ``persist_change`` appends ``cm:write`` to the shared event log and increments ``calls``,
    ``converge`` appends ``reload``, mirroring the pipeline's persist-then-broadcast order."""

    def __init__(self, events: list[str], cm: FakeCM) -> None:
        self._events = events
        self._cm = cm
        self.writes: list[dict[str, Any]] = []
        self.calls = 0
        self.refuse_build_on: set[int] = set()
        self.fail_persist_on: set[int] = set()
        self.fail_reload_on: set[int] = set()
        self.fail_broadcast_on: set[int] = set()
        self.unconfirmed_on: set[int] = set()
        self.raise_on_validate: Exception | None = None

    def read_manifest_document(self) -> dict[str, Any]:
        """The preview read the installer's pre-flights take (collision check, the update's
        remove-then-collide preview, the uninstall probe): a copy the caller owns."""
        return copy.deepcopy(self._cm.read_manifest_preserved())

    async def apply_change(self, mutator: Any) -> ApplyResult:
        return await self.converge(await self.persist_change(mutator))

    async def apply_env_and_change(self, prepare: Any, *, judge_setting_values: bool = True) -> ApplyResult:
        """The combined write over a store that holds no env."""
        _changes, mutator = await prepare({})
        return await self.apply_change(mutator)

    async def persist_change(self, mutator: Any) -> PersistedChange:
        document = copy.deepcopy(self._cm._manifest)
        mutator(document)  # the structural provides patch (may raise, e.g. a collision)
        self._validate_resolved(document)  # the pipeline's pre-persist RESOLVED-projection gate
        return self._write(document)

    async def converge(self, persisted: PersistedChange) -> ApplyResult:
        return self._reload(persisted)

    def _validate_resolved(self, document: dict[str, Any]) -> None:
        # Materialize the ``!ENV`` markers exactly as ConfigService does, then validate
        # the schema — so a marker on a non-string field is checked against its resolved
        # value, never the literal marker string. ``raise_on_validate`` stands in for an
        # invariant the pipeline evaluates in this same gate (e.g. backend-needs-bus).
        if self.raise_on_validate is not None:
            raise self.raise_on_validate
        resolved = parse_manifest_expanded(dump_manifest(cast("Any", document)))
        validated_manifest(resolved, document)

    async def deployment_ownership(self, op_name: str) -> DeploymentOwnership:
        return DeploymentOwnership()

    def effective_env(self, changes: dict[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        # The preview's missing-env computation reads the effective env through this
        # seam (the stored keys the deployment does not set, overlaid on the process env).
        # The fake tracks no env store, so the process env plus any ``changes`` stands in.
        return {**os.environ, **{key: value for key, value in changes.items() if not ownership.owns(key)}}

    def _write(self, document: dict[str, Any]) -> PersistedChange:
        idx = self.calls
        self.calls += 1
        if idx in self.refuse_build_on:
            raise UnstartableConfigError(f"build refused at call {idx}")
        if idx in self.fail_persist_on:
            raise RuntimeError(f"manifest persist failed at call {idx}")
        self._events.append("cm:write")
        self._cm._manifest = copy.deepcopy(document)
        self.writes.append(copy.deepcopy(document))
        return PersistedChange(document=document, built=BuiltGeneration(None, None, FakeBus().identity, None, {}))

    def _reload(self, persisted: PersistedChange) -> ApplyResult:
        # The persist this convergence follows is the latest one.
        idx = self.calls - 1
        document = persisted.document
        self._events.append("reload")
        if idx in self.fail_reload_on:
            raise FleetBroadcastError("reload_config", _fleet_report(), RuntimeError(f"reload failed at call {idx}"))
        if idx in self.fail_broadcast_on:
            raise FleetBroadcastError(
                "reload_config", _unreachable_report(), RuntimeError(f"broadcast failed at call {idx}")
            )
        fleet = _unconfirmed_report() if idx in self.unconfirmed_on else _fleet_report()
        return ApplyResult(fleet=fleet, local={"reloaded": True}, document=document)


class FakeFleetHold:
    """A held fake fleet lock: records its downgrade to shared."""

    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.shared = False

    async def downgrade(self) -> None:
        self._events.append("lock:downgrade")
        self.shared = True


class FakeFleetLock:
    def __init__(self, events: list[str], *, held: bool = False) -> None:
        self._events = events
        self.held = held

    def __call__(self):
        return self._cm()

    @asynccontextmanager
    async def _cm(self):
        if self.held:
            raise OperationInProgressError("another marketplace operation is in progress; retry shortly")
        self._events.append("lock:acquire")
        try:
            yield FakeFleetHold(self._events)
        finally:
            self._events.append("lock:release")


async def no_name_held(names: Collection[str]) -> dict[str, str]:
    return {}


class Harness:
    """The recording fakes wired into one :class:`Installer`.

    ``plugins_dir`` is a fresh temporary plugins directory, removed with the harness; a test
    sets it to ``None`` to run with ``TAI_PLUGINS_DIR`` unset."""

    def __init__(self, **cm_kwargs) -> None:
        self.plugins_dir: Path | None = Path(tempfile.mkdtemp(prefix="tai42-plugins-"))
        weakref.finalize(self, shutil.rmtree, self.plugins_dir, True)
        self.events: list[str] = []
        self.registry = FakeRegistry(self.events)
        self.pip = FakePip(self.events)
        self.store = FakeStore(self.events)
        self.fleet = FakeFleetLock(self.events)
        self.cm = FakeCM(self.events, **cm_kwargs)
        self.svc = FakeConfigService(self.events, self.cm)
        self.holders: dict[str, str] = {}
        self.names_asked: list[list[str]] = []

    async def name_holders(self, names: Collection[str]) -> dict[str, str]:
        """The one list of tools' and connectors' names, holding ``holders``."""
        self.names_asked.append(list(names))
        return {name: self.holders[name] for name in names if name in self.holders}

    def installer(
        self, *, owned_routes: Any = None, reserved_prefixes: Any = None, converge: Convergence | None = None
    ) -> Installer:
        # The fakes duck-type the real collaborators; cast past the typed params.
        # ``owned_routes`` / ``reserved_prefixes`` default to the live seams; a route
        # test injects a deterministic set instead of the process registry/settings.
        # ``converge`` defaults to the fleet convergence; the host-side door injects its own.
        extra: dict[str, Any] = {}
        if owned_routes is not None:
            extra["owned_routes"] = owned_routes
        if reserved_prefixes is not None:
            extra["reserved_prefixes"] = reserved_prefixes
        if converge is not None:
            extra["converge"] = converge
        return Installer(
            registry=cast(Any, self.registry),
            pip_runner=self.pip,
            store=cast(Any, self.store),
            config_service=cast(Any, self.svc),
            fleet_lock=self.fleet,
            config_manager=self.cm,
            plugins_dir=lambda: self.plugins_dir,
            name_holders=self.name_holders,
            **extra,
        )


def image_without_the_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build against an image that does not provide the package :func:`make_spec` names.

    A development environment holds every plugin of the workspace, that one among them."""
    read = build_module.image_distributions

    def without(layer_root: Path) -> dict[str, Distribution]:
        return {name: dist for name, dist in read(layer_root).items() if name != "tai42-toolbox"}

    monkeypatch.setattr(build_module, "image_distributions", without)


def fake_verified_fetch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Build against :func:`image_without_the_plugin`, with ``fetch_verified_artifact`` patched to record its args and
    write a stand-in archive where the real fetch writes the verified download.
    Lets a test assert the installer fetched the registry artifact_ref + sha256
    and pip-installed the archive it keeps under the plugins directory."""
    calls: list[dict[str, Any]] = []

    async def fake(package, version, artifact_ref, sha256, dest_dir):
        path = dest_dir / f"{package}-{version}.tar.gz"
        path.write_bytes(b"verified archive")
        calls.append(
            {"package": package, "version": version, "artifact_ref": artifact_ref, "sha256": sha256, "path": path}
        )
        return path

    image_without_the_plugin(monkeypatch)
    monkeypatch.setattr(build_module, "fetch_verified_artifact", fake)
    return calls


def another_door_writes_and_the_reload_fails(h: Harness, entry: dict[str, Any]) -> None:
    """The next change lands, another config door appends ``entry`` to the manifest's tools, then its reload fails."""
    converge = h.svc.converge

    async def _converge(_persisted: PersistedChange) -> ApplyResult:
        h.svc.converge = converge  # type: ignore[method-assign]
        await h.svc.apply_change(lambda document: document.setdefault("tools", []).append(entry))
        raise FleetBroadcastError("reload_config", _fleet_report(), RuntimeError("reload failed"))

    h.svc.converge = _converge  # type: ignore[method-assign]
