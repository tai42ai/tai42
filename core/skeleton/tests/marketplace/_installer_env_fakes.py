"""Fakes for the installer's env pipeline: the config service writing env values and the manifest entry in one
transaction, wired into one :class:`Installer` by :class:`Harness`."""

from __future__ import annotations

import copy
import shutil
import tempfile
import weakref
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from tai42_contract.plugins import PluginSpec
from tests._fakes.plugin_environment_dists import lay_server_requirement

from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.config.boundary import refuse_dangling_env_markers
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.errors import OrphanEnvWriteError
from tai42_skeleton.config.service.results import ApplyResult, BuiltGeneration, PersistedChange
from tai42_skeleton.marketplace.installer import Installer
from tai42_skeleton.marketplace.pip import PipRunner
from tai42_skeleton.marketplace.store import InstallRecord

from ._installer_fakes import listed_versions, no_name_held


def _fleet_report() -> FleetResult:
    return FleetResult(op="reload_config", results=[])


class _FakeRegistry:
    def __init__(self) -> None:
        self.resolved: dict[str, Any] | None = None

    async def resolve(self, ns: str, name: str, version: str | None = None) -> dict[str, Any]:
        assert self.resolved is not None
        return self.resolved

    async def versions(self, ns: str, name: str) -> list[dict[str, Any]]:
        return listed_versions(self.resolved)


class _FakePip:
    """Lays the server package a build pins into its venv, declaring the spec's command as its script."""

    async def __call__(self, args: list[str], /, *, env: Mapping[str, str] | None = None) -> str:
        lay_server_requirement(args, {"tai42-pg-mcp": ["pg-mcp-server"]})
        return "pip ok"


class _FakeStore:
    def __init__(self) -> None:
        self.rows: dict[str, InstallRecord] = {}

    async def get(self, ref: str) -> InstallRecord | None:
        return self.rows.get(ref)

    async def record(self, ref, version, source, repository_url, tag, artifact_ref, sha256, spec, **kw) -> None:
        self.rows[ref] = InstallRecord(
            ref=ref,
            version=version,
            source=source,
            repository_url=repository_url,
            tag=tag,
            artifact_ref=artifact_ref,
            sha256=sha256,
            spec=spec,
            installed_at=datetime.now(UTC),
            **kw,
        )

    async def restore(self, record: InstallRecord) -> None:
        self.rows[record.ref] = record

    async def delete(self, ref: str) -> bool:
        return self.rows.pop(ref, None) is not None

    async def list_installed(self) -> list[InstallRecord]:
        return list(self.rows.values())

    def preload(self, spec: PluginSpec) -> None:
        self.rows[spec.ref] = InstallRecord(
            ref=spec.ref,
            version=spec.version,
            source="pypi",
            repository_url=None,
            tag=None,
            artifact_ref=None,
            sha256=None,
            spec=spec.model_dump(mode="json"),
            installed_at=datetime.now(UTC),
        )


class _FakeCM:
    def __init__(self, manifest: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> None:
        self._manifest = manifest or {}
        self._env = dict(env or {})

    def read_manifest_preserved(self) -> dict[str, Any]:
        return copy.deepcopy(self._manifest)

    def read_env(self) -> dict[str, str]:
        return dict(self._env)

    def write_env(self, changes: dict[str, str]) -> None:
        for key, value in changes.items():
            if value == "":
                self._env.pop(key, None)
            else:
                self._env[key] = value


class _FakeSvc:
    """Mirrors ConfigService's mcp-relevant doors closely enough to exercise the
    installer's combined-pipeline routing + unwind: ``apply_env_and_change`` validates
    the mutated manifest against the effective env (dangling → ValueError), writes the
    env FIRST, then persists the manifest — raising :class:`OrphanEnvWriteError` on a
    persist failure with the env write STANDING."""

    def __init__(self, cm: _FakeCM) -> None:
        self._cm = cm
        self.fail_persist = False
        self.env_change_calls = 0

    def read_manifest_document(self) -> dict[str, Any]:
        return copy.deepcopy(self._cm.read_manifest_preserved())

    async def apply_change(self, mutator: Any) -> ApplyResult:
        return await self.converge(await self.persist_change(mutator))

    async def persist_change(self, mutator: Any) -> PersistedChange:
        document = copy.deepcopy(self._cm._manifest)
        mutator(document)
        self._cm._manifest = document
        return PersistedChange(document=document, built=BuiltGeneration(None, None, None))

    async def converge(self, persisted: PersistedChange) -> ApplyResult:
        return ApplyResult(fleet=_fleet_report(), local={"reloaded": True}, document=persisted.document)

    async def deployment_ownership(self, op_name: str) -> DeploymentOwnership:
        return DeploymentOwnership()

    def effective_env(self, changes: dict[str, str], ownership: DeploymentOwnership) -> dict[str, str]:
        import os

        stored = {**self._cm.read_env(), **changes}
        return {**os.environ, **{key: value for key, value in stored.items() if not ownership.owns(key)}}

    async def apply_env_change(self, changes: dict[str, str]) -> ApplyResult:
        # Counted so a test can assert the unwind fired NO env change (no fleet broadcast)
        # on a pre-persist refusal where nothing actually landed in the store.
        self.env_change_calls += 1
        self._cm.write_env(changes)
        return ApplyResult(fleet=_fleet_report(), local={"reloaded": True}, document=None)

    async def apply_derived_env_change(self, derive: Any, *, judge_setting_values: bool = True) -> ApplyResult:
        return await self.apply_env_change(derive(self._cm.read_env()))

    async def apply_env_and_change(
        self, prepare: Any, *, manifest_pointer: str | None = None, judge_setting_values: bool = True
    ) -> ApplyResult:
        import os

        stored = self._cm.read_env()
        changes, mutator = await prepare(stored)
        candidate = copy.deepcopy(self._cm._manifest)
        mutator(candidate)
        effective = {**os.environ, **{k: v for k, v in changes.items() if v != ""}}
        refuse_dangling_env_markers(candidate, effective)  # dangling → ValueError, before any write
        self._cm.write_env(changes)  # env-write FIRST
        if self.fail_persist:
            raise OrphanEnvWriteError(
                f"The manifest was not written at {manifest_pointer}: disk full", settings=sorted(changes), rerun=True
            )
        self._cm._manifest = candidate
        return ApplyResult(fleet=_fleet_report(), local={"reloaded": True}, document=candidate)


class _FakeFleetHold:
    shared = False

    async def downgrade(self) -> None:
        self.shared = True


class FakeFleetLock:
    def __call__(self):
        return self._cm()

    @asynccontextmanager
    async def _cm(self):
        yield _FakeFleetHold()


class Harness:
    def __init__(self, manifest: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> None:
        self.plugins_dir = Path(tempfile.mkdtemp(prefix="tai42-plugins-"))
        weakref.finalize(self, shutil.rmtree, self.plugins_dir, True)
        self.registry = _FakeRegistry()
        self.pip: PipRunner = _FakePip()
        self.store = _FakeStore()
        self.cm = _FakeCM(manifest, env)
        self.svc = _FakeSvc(self.cm)

    def installer(self, *, plugins_dir: Callable[[], Path | None] | None = None) -> Installer:
        """The installer over the harness's own plugins directory, or over the one ``plugins_dir`` names."""
        return Installer(
            registry=cast(Any, self.registry),
            pip_runner=self.pip,
            store=cast(Any, self.store),
            config_service=cast(Any, self.svc),
            fleet_lock=FakeFleetLock(),
            config_manager=self.cm,
            plugins_dir=plugins_dir or (lambda: self.plugins_dir),
            name_holders=no_name_held,
        )
