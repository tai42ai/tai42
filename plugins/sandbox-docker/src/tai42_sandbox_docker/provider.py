"""The Docker :class:`~tai42_kit.sandbox.ManagedSandbox` implementation.

Registers the :class:`DockerSandbox` provider as an import side effect. The kit base
owns the durable session ledger, TTL bookkeeping, every verb, the recovery's decisions, and
the session-create policy chokepoint; this module implements only the runtime PRIMITIVES the
base calls — making and removing a key's two durable volumes, creating and destroying a session's
container, listing the ones that still stand.

It drives a REMOTE Docker engine over the Docker Engine API (aiodocker over aiohttp):
it spawns no local process, holds no host socket, and mounts no host path. A session
container is hardened (``no-new-privileges``, all capabilities dropped, unprivileged)
and mounts ONLY its own workspace and home volumes, so it can never read the mTLS client
identity that speaks the engine control API.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    ProviderCapabilities,
    SandboxDurability,
    SandboxError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    MARKER_DURABILITY,
    MARKER_NETWORK,
    MARKER_ROW,
    MARKER_SANDBOX,
    MARKER_WORKSPACE,
    ClaimRenewal,
    ComputeMarkers,
    ListedCompute,
    ManagedSandbox,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    remove_fallen_compute,
)
from tai42_kit.sandbox.network import ReachPolicy
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_sandbox_docker.attach import ExecAttacher
from tai42_sandbox_docker.container_config import (
    INTERNAL_NETWORK,
    NETWORK_MODES,
    build_network_mode_container_config,
    home_volume_name,
    label_filter,
    workspace_volume_name,
)
from tai42_sandbox_docker.engine_connection import EngineConnection
from tai42_sandbox_docker.installed_filter import forget_installed_filter, installed_filter
from tai42_sandbox_docker.sessions import DockerSandboxSession
from tai42_sandbox_docker.settings import DockerSandboxSettings, docker_sandbox_settings

if TYPE_CHECKING:
    from tai42_kit.sandbox import ManagedSandboxSession
    from tai42_kit.sandbox.ledger import SessionRow

logger = logging.getLogger(__name__)

# The states, as the engine's container list reads them, of a container that still stands: one
# coming up and one that runs.
_STANDING_STATES = frozenset({"created", "running"})


def _container_gone(exc: DockerError) -> bool:
    """Whether a container delete failed because the container is gone or another delete of it is in progress."""
    return exc.status == 404 or (exc.status == 409 and "is already in progress" in exc.message)


class DockerSandbox(ManagedSandbox):
    """Docker sandbox provider: per-session containers on a REMOTE engine.

    Implements the kit base's runtime primitives against aiodocker; the base owns the
    ledger, TTL, reap, and the create-time policy chokepoint. A persistent key's two
    named volumes outlive the session, its sleep and its reap; only an explicit
    ``destroy_session`` or ``remove_workspace`` removes them, and even then UNFORCED so the
    engine's "volume in use" guard blocks removal while a container still mounts one.
    """

    def __init__(
        self,
        *,
        docker: Any | None = None,
        attach: ExecAttacher | None = None,
        settings: DockerSandboxSettings | None = None,
    ) -> None:
        """Store the optional injected ``docker`` client, exec ``attach`` and ``settings`` override.

        The engine is connected to only when first used.
        """
        super().__init__()
        self._settings_override = settings
        self._engine = EngineConnection(
            self._settings, docker=docker, attach=attach, on_engine_gone=self._forget_installed_filter
        )

    def _settings(self) -> DockerSandboxSettings:
        return self._settings_override or docker_sandbox_settings()

    def _forget_installed_filter(self) -> None:
        forget_installed_filter(self._settings().host)

    def dispatch_settings(self) -> DockerSandboxSettings:
        """The ``SANDBOX_DOCKER_`` group: its exec default and reap interval are this provider's."""
        return self._settings()

    # -- provider primitives -------------------------------------------------

    async def capabilities(self) -> ProviderCapabilities:
        """Every network tier, container isolation, the resource caps and a create-time env; no prepared environment."""
        return ProviderCapabilities(
            tiers=frozenset(NETWORK_MODES),
            isolation=frozenset({"none", "container"}),
            caps=True,
            create_env=True,
        )

    async def _ready_engine_for(self, spec: SandboxSessionSpec) -> dict[str, Any]:
        """Ready the engine for a container of ``spec`` and return its config; nothing of the session is made.

        A spec the engine cannot enforce is refused, and the network and the image ensured.
        """
        settings = self._settings()
        config = build_network_mode_container_config(
            spec,
            default_cpu=settings.default_cpu,
            default_memory_mb=settings.default_memory_mb,
        )
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            if spec.network == "internal":
                await self._ensure_internal_network(docker)
            await self._ensure_image(docker, config["Image"], settings.pull_policy)
        return config

    async def _ensure_disks(self, workspace_key: str, spec: SandboxSessionSpec) -> None:
        """Make the workspace's and the home's volume of ``workspace_key`` where none stand.

        The engine is readied first: a create it would fail leaves no disk without its marker.
        """
        await self._ready_engine_for(spec)
        docker = await self._engine.client()
        made: list[str] = []
        try:
            async with self._engine.typed_errors():
                for name in (workspace_volume_name(workspace_key), home_volume_name(workspace_key)):
                    if not await self._volume_stands(docker, name):
                        made.append(name)
                        await self._create_volume(docker, name, workspace_key)
        except (asyncio.CancelledError, Exception) as failed:
            await finish_after_failure(
                self._remove_volumes(made),
                failed,
                timeout_seconds=self.sandbox_settings().create_timeout_seconds,
                what=f"the removal of the half-made disks of workspace {workspace_key}",
            )

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        config = await self._ready_engine_for(spec)
        markers = ComputeMarkers.of_session(
            workspace_key=row.workspace_key, row_id=row.id, spec=spec, way_hosts=tuple(way_host_addresses)
        )
        config["Labels"] |= markers.as_text()
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            container = await docker.containers.create(config)
            await container.start()
        return {"container": container.id}

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        container_id = str(provider_ref["container"])
        docker = await self._engine.client()
        return DockerSandboxSession(
            sandbox=self,
            engine=self._engine,
            session_id=container_id,
            container=docker.containers.container(container_id),
            home_path=row.home_path,
        )

    async def _volume_stands(self, docker: Any, name: str) -> bool:
        try:
            await docker.volumes.get(name)
        except DockerError as exc:
            if exc.status != 404:
                raise
            return False
        return True

    async def _create_volume(self, docker: Any, name: str, workspace_key: str) -> None:
        """Create the durable volume ``name`` of ``workspace_key``.

        If the engine cannot provide a named volume the persistent request is REJECTED — never downgraded
        to ephemeral.
        """
        try:
            await docker.volumes.create(
                {
                    "Name": name,
                    "Labels": {
                        MARKER_SANDBOX: "1",
                        MARKER_WORKSPACE: workspace_key,
                        MARKER_DURABILITY: "persistent",
                    },
                }
            )
        except DockerError as exc:
            raise SandboxSpecRejectedError(
                f"provider cannot honor a persistent workspace: the engine refused to create the "
                f"durable volume {name!r} ([{exc.status}] {exc.message})"
            ) from exc

    async def _ensure_image(self, docker: Any, image: str, pull_policy: str) -> None:
        try:
            await docker.images.inspect(image)
        except DockerError as exc:
            if exc.status != 404:
                raise self._engine.engine_error(exc) from exc
        else:
            return
        if pull_policy == "never":
            raise SandboxError(
                f"image {image!r} is absent on the engine and pull_policy is 'never' (airgapped): refusing to pull"
            )
        try:
            await docker.images.pull(from_image=image)
        except DockerError as exc:
            raise self._engine.engine_error(exc) from exc

    async def _ensure_internal_network(self, docker: Any) -> None:
        try:
            await docker.networks.get(INTERNAL_NETWORK)
        except DockerError as exc:
            if exc.status != 404:
                raise self._engine.engine_error(exc) from exc
        else:
            return
        try:
            await docker.networks.create({"Name": INTERNAL_NETWORK, "Internal": True, "Labels": {MARKER_SANDBOX: "1"}})
        except DockerError as exc:
            if exc.status == 409:
                # A concurrent create won the name: adopt it.
                return
            raise self._engine.engine_error(exc) from exc

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        """Write the whole filter for ``reach``; where that fails, every running session's row id.

        One filter serves every session on the engine, so a failed write is every running
        session's. With none running, or none that could be listed, the failure is raised.
        """
        settings = self._settings()
        engine_name = settings.host
        held = await installed_filter(engine_name)
        try:
            docker = await self._engine.client()
            await self._ensure_image(docker, settings.netfilter_image, settings.pull_policy)
            async with held.lock:
                await held.install(
                    docker, self._engine, settings.netfilter_image, self.sandbox_settings().internal_cidrs, reach
                )
        except SandboxError as failed:
            held.installed = False
            try:
                row_ids = await self._running_session_rows()
            except SandboxError as unlisted:
                raise failed from unlisted
            if not row_ids:
                raise
            logger.exception(
                "the reach could not be written to the filter of the Docker engine %s, which every running session "
                "goes through",
                engine_name,
            )
            return row_ids
        return []

    async def _running_session_rows(self) -> list[str]:
        """The row id of each running session container."""
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            containers = await docker.containers.list(filters=label_filter(MARKER_NETWORK))
        return [
            container["Labels"][MARKER_ROW]
            for container in containers
            if container["State"] == "running" and MARKER_ROW in (container["Labels"] or {})
        ]

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        """Delete the session's container with its anonymous volume; the named volumes are kept.

        A container gone, or one another delete is already removing, is the act done. Returns
        whether this call deleted it.
        """
        container_id = str(provider_ref["container"])
        docker = await self._engine.client()
        deleted = True
        async with self._engine.typed_errors():
            try:
                await docker.containers.container(container_id).delete(force=True, v=True)
            except DockerError as exc:
                if not _container_gone(exc):
                    raise
                deleted = False
        return deleted

    async def _remove_disks(self, workspace_key: str) -> None:
        await self._remove_volumes([workspace_volume_name(workspace_key), home_volume_name(workspace_key)])

    async def _remove_volumes(self, names: Sequence[str]) -> None:
        """Remove the durable volumes ``names``; one already gone is removed."""
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            for name in names:
                try:
                    volume = await docker.volumes.get(name)
                    # UNFORCED: the engine's own "volume in use" refusal is the cross-worker
                    # reference guard — surface it, never retry with force.
                    await volume.delete(force=False)
                except DockerError as exc:
                    if exc.status != 404:
                        raise

    async def _list_objects(self) -> list[ProviderObject]:
        """The session containers that still stand, ``created`` or ``running``; never a volume or an unkeyed container.

        A session container in any other state, as the one list call reads it, no longer stands:
        it is removed by its id there, logged at warning naming its key where this call removed it,
        and not listed.
        """
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            containers = await docker.containers.list(all="true", filters=label_filter(MARKER_WORKSPACE))
        listed: list[ProviderObject] = []
        for container in containers:
            labels = container["Labels"] or {}
            ref: ProviderRef = {"container": container.id}
            state = container["State"]
            if state in _STANDING_STATES:
                listed.append(
                    ListedCompute(
                        workspace_key=labels[MARKER_WORKSPACE],
                        durability=cast("SandboxDurability", labels[MARKER_DURABILITY]),
                        row_id=labels.get(MARKER_ROW),
                        provider_ref=ref,
                    )
                )
                continue
            await remove_fallen_compute(
                lambda ref=ref: self._destroy_compute(ref),
                owner=f"workspace {labels[MARKER_WORKSPACE]}",
                descriptor=container.id,
                why=f"its state is {state}",
            )
        return listed


# Plain call (not decorator) so ``DockerSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(DockerSandbox)
