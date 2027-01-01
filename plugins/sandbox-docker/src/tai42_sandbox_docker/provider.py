"""The Docker :class:`~tai42_kit.sandbox.ManagedSandbox` implementation.

Registers the :class:`DockerSandbox` provider as an import side effect. The kit base
owns the durable session ledger, TTL bookkeeping, every verb, the recovery's decisions, and
the session-create policy chokepoint; this module implements only the runtime PRIMITIVES the
base calls — making and removing a key's two durable volumes, creating and destroying a session's
container with its way hosts' accepts, building and removing a prepared environment's image,
listing the ones that still stand, reporting a container's caps, and writing a reach to the
engine's packet filter, which every create and build installs first.

It drives a REMOTE Docker engine over the Docker Engine API (aiodocker over aiohttp):
it spawns no local process, holds no host socket, and mounts no host path. A session
container is hardened (``no-new-privileges``, all capabilities dropped, unprivileged)
and mounts ONLY its own workspace and home volumes, so it can never read the mTLS client
identity that speaks the engine control API.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING, Any

import aiohttp  # pyright: ignore[reportMissingImports]
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    SANDBOX_DISKS,
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxDisk,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxIsolation,
    SandboxNetwork,
    SandboxResourceReading,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    MARKER_ENVIRONMENT,
    MARKER_NETWORK,
    MARKER_WORKSPACE,
    ClaimRenewal,
    ComputeMarkers,
    DiskMarkers,
    ListedCompute,
    ListedEnvironment,
    ManagedSandbox,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxDiskGoneError,
    check_reach,
    reach_in_force,
    remove_fallen_compute,
    way_hosts_of,
)
from tai42_kit.sandbox.create_checks import check_prepare_reach
from tai42_kit.sandbox.network import ReachPolicy
from tai42_kit.sandbox.verb_failures import failing_as_sandbox_error
from tai42_kit.settings import unset_required_settings
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_sandbox_docker.attach import ExecAttacher
from tai42_sandbox_docker.container_config import (
    MARKER_MAC,
    MARKER_MAKE,
    build_container_config,
    container_name,
    effective_caps,
    engine_caps,
    label_filter,
    random_mac_address,
    refuse_unenforceable,
    refuse_unheld_by_engine,
    reported_caps,
    session_image,
    volume_name,
)
from tai42_sandbox_docker.engine_connection import EngineConnection, engine_response
from tai42_sandbox_docker.environment_image import (
    ENVIRONMENT_REPOSITORY,
    build_context,
    build_params,
    environment_dockerfile,
    environment_mount,
    environment_tag,
    read_build_output,
)
from tai42_sandbox_docker.installed_filter import FilterWriter, forget_installed_filter, installed_filter
from tai42_sandbox_docker.netfilter import own_accepts_removal_script, own_accepts_script
from tai42_sandbox_docker.sessions import DockerSandboxSession
from tai42_sandbox_docker.settings import DockerSandboxSettings, docker_sandbox_settings
from tai42_sandbox_docker.tier_networks import TIER_NETWORKS, bridge_of, build_network_config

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
        # A process forked from this one holds the reach as it was at its fork.
        self._pid = os.getpid()

    def _settings(self) -> DockerSandboxSettings:
        return self._settings_override or docker_sandbox_settings()

    def _forget_installed_filter(self) -> None:
        forget_installed_filter(self._settings().host)

    def dispatch_settings(self) -> DockerSandboxSettings:
        """The ``SANDBOX_DOCKER_`` group: its reap interval is this provider's."""
        return self._settings()

    def missing_settings(self) -> tuple[str, ...]:
        """``SANDBOX_DOCKER_HOST`` and ``SANDBOX_DOCKER_NETFILTER_IMAGE``, each while unset; none where injected."""
        if self._settings_override is not None:
            return ()
        return unset_required_settings(DockerSandboxSettings)

    # -- provider primitives -------------------------------------------------

    async def capabilities(self) -> ProviderCapabilities:
        """Every tier with the allow-list and the internal ranges, container isolation, the caps, an env, an image."""
        return ProviderCapabilities(
            tiers=frozenset(TIER_NETWORKS),
            egress_allow_list=True,
            internal_cidrs=True,
            isolation=frozenset({"none", "container"}),
            caps=True,
            create_env=True,
            environment=SandboxEnvironmentCapability(form="image", apt=True, custom_image=True),
        )

    @failing_as_sandbox_error
    async def refuse_unheld_caps(self, *, cpu: float | None, memory_mb: int | None) -> None:
        """Refuse a cap given that the engine cannot hold; it is asked only where there is one."""
        if cpu is None and memory_mb is None:
            return
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            info = await docker.system.info()
        refuse_unheld_by_engine(cpu, memory_mb, held=engine_caps(info))

    def _effective_caps(self, spec: SandboxSessionSpec) -> tuple[float | None, int | None]:
        settings = self._settings()
        return effective_caps(spec.cpu, spec.memory_mb, settings.default_cpu, settings.default_memory_mb)

    async def _ready_engine_for(self, spec: SandboxSessionSpec, image: str | None) -> None:
        """Refuse what of ``spec`` the engine cannot enforce, then ready the engine for ``image`` on its tier."""
        settings = self._settings()
        refuse_unenforceable(spec, default_cpu=settings.default_cpu, default_memory_mb=settings.default_memory_mb)
        await self._ready_engine(spec.network, image)

    async def _ready_engine(self, tier: SandboxNetwork, image: str | None) -> None:
        """Ensure ``tier``'s network, ``image`` where one is named, and the filter's helper image.

        Every image is ensured here, before any hold of the filter's lock, so a pull never holds it.
        """
        settings = self._settings()
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            await self._ensure_tier_network(docker, tier)
        if image is not None:
            await self._ensure_image(docker, image, settings.pull_policy)
        await self._ensure_image(docker, settings.netfilter_image, settings.pull_policy)

    async def _ready_for_disks(self, spec: SandboxSessionSpec) -> None:
        """Ready the engine for ``spec``, so a create it would fail leaves no disk without its marker.

        A spec naming a prepared environment has its image ensured by the prepare.
        """
        await self._ready_engine_for(spec, spec.image)

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            return await self._volume_stands(docker, volume_name(workspace_key, disk))

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            return await self._create_volume(docker, volume_name(workspace_key, disk), workspace_key)

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        """Bring up the session's container on its tier's network, its way hosts' accepts written before its start.

        The filter's check, the reach's second read, the create, the accepts and the start run in one
        hold of the filter's lock, so the container joins the filter this hold found or installed.
        What the create made is removed by its id once the hold is released.
        """
        image = session_image(spec, environment)
        await self._ready_engine_for(spec, image)
        settings = self._settings()
        docker = await self._engine.client()
        if spec.durability == "persistent":
            await self._refuse_gone_disks(docker, row.workspace_key)
        mac_address = random_mac_address()
        markers = ComputeMarkers.of_session(
            workspace_key=row.workspace_key, row_id=row.id, spec=spec, way_hosts=tuple(way_host_addresses)
        )
        config = build_container_config(
            spec,
            image=image,
            image_user=await self._image_user(docker, image),
            markers=markers,
            mac_address=mac_address,
            default_cpu=settings.default_cpu,
            default_memory_mb=settings.default_memory_mb,
        )
        container: Any = None
        try:
            async with self._filter_installed(docker) as reach:
                check_reach(spec, reach)
                async with self._engine.typed_errors():
                    container = await self._create_container(
                        docker, config, container_name(row.workspace_key, spec.durability), renew
                    )
                    if way_host_addresses:
                        await self._filter_writer(docker).run(own_accepts_script(mac_address, way_host_addresses))
                    await container.start()
        except (asyncio.CancelledError, Exception) as failed:
            if container is None:
                raise
            await finish_after_failure(
                self._destroy_compute({"container": container.id}),
                failed,
                timeout_seconds=self.sandbox_settings().create_timeout_seconds,
                what=f"the removal of the half-made container {container.id}",
            )
        return {"container": container.id}

    def _filter_writer(self, docker: Any) -> FilterWriter:
        return FilterWriter(
            docker, self._engine, self._settings().netfilter_image, self.sandbox_settings().internal_cidrs
        )

    @contextlib.asynccontextmanager
    async def _filter_installed(self, docker: Any) -> AsyncIterator[ReachPolicy]:
        """Hold the filter's lock, the filter installed where not taken to stand with the reach in force; yield it.

        The reach is read inside the hold, so the act under it is checked against the reach its filter is taken to hold.
        """
        held = await installed_filter(self._settings().host)
        async with held.lock:
            reach = reach_in_force()
            await held.ensure_installed(self._filter_writer(docker), reach, forked=os.getpid() != self._pid)
            yield reach

    async def _create_container(self, docker: Any, config: dict[str, Any], name: str, renew: ClaimRenewal) -> Any:
        """Create the container ``name`` of ``config``; one standing under the name is removed, once, after ``renew``.

        Only a persistent key's name is drawn twice, so the one standing is that key's, left by a
        creator that stopped. The caller holds the filter's lock, inside which the leftover's accepts
        are removed.
        """
        try:
            return await docker.containers.create(config, name=name)
        except DockerError as exc:
            if exc.status != 409:
                raise
        await renew()
        try:
            leftover = await docker.containers.get(name)
        except DockerError as exc:
            if exc.status != 404:
                raise
        else:
            await self._delete_container(docker, leftover.id)
            await self._remove_own_accepts(docker, leftover.id, leftover["Config"]["Labels"] or {})
            logger.warning(
                "removed the container %s left standing under the name %s, then created the session's anew",
                leftover.id,
                name,
            )
        return await docker.containers.create(config, name=name)

    async def _refuse_gone_disks(self, docker: Any, workspace_key: str) -> None:
        """Raise :class:`SandboxDiskGoneError` for the first of ``workspace_key``'s volumes that does not stand.

        The engine makes a missing named volume anew at a create that mounts it, so each is read first.
        """
        async with self._engine.typed_errors():
            for disk in SANDBOX_DISKS:
                if not await self._volume_stands(docker, volume_name(workspace_key, disk)):
                    raise SandboxDiskGoneError(disk)

    async def _describe_compute(
        self, provider_ref: ProviderRef
    ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        """The cpu, in cores, and the memory, in megabytes, the engine reports the container capped at."""
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            shown = await docker.containers.container(str(provider_ref["container"])).show()
        cpu, memory_mb = reported_caps(shown["HostConfig"])
        return (
            SandboxResourceReading(reason="the container runs with no cpu cap")
            if cpu is None
            else SandboxResourceReading(value=cpu),
            SandboxResourceReading(reason="the container runs with no memory cap")
            if memory_mb is None
            else SandboxResourceReading(value=memory_mb),
        )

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

    async def _create_volume(self, docker: Any, name: str, workspace_key: str) -> bool:
        """Create the durable volume ``name`` of ``workspace_key``; ``False`` where another create made it first.

        If the engine cannot provide a named volume the persistent request is REJECTED — never downgraded
        to ephemeral.
        """
        make_id = secrets.token_hex(16)
        try:
            volume = await docker.volumes.create(
                {
                    "Name": name,
                    "Labels": {**DiskMarkers(workspace_key=workspace_key).as_text(), MARKER_MAKE: make_id},
                }
            )
        except DockerError as exc:
            raise SandboxSpecRejectedError(
                f"provider cannot honor a persistent workspace: the engine refused to create the "
                f"durable volume {name!r} ([{exc.status}] {exc.message})"
            ) from exc
        shown = await volume.show()
        return (shown["Labels"] or {}).get(MARKER_MAKE) == make_id

    async def _ensure_image(self, docker: Any, image: str, pull_policy: str) -> None:
        """Pull ``image`` where the engine lacks it.

        An engine error or a connection failure raises as a :class:`SandboxError`; any other exception
        of the engine client raises as it is.
        """
        if await self._image_id(docker, image) is not None:
            return
        if pull_policy == "never":
            raise SandboxError(
                f"image {image!r} is absent on the engine and pull_policy is 'never' (airgapped): refusing to pull"
            )
        async with self._engine.typed_errors():
            await docker.images.pull(from_image=image)

    async def _ensure_tier_network(self, docker: Any, tier: SandboxNetwork) -> None:
        """Make ``tier``'s network where none stands; one that stands is the tier's only where it fixes its bridge.

        The filter matches the tier's bridge by name, so a network of that name on another bridge
        is refused, never joined.
        """
        config = build_network_config(tier)
        name, bridge = config["Name"], TIER_NETWORKS[tier].bridge
        standing = await self._listed_network(docker, name)
        if standing is None:
            try:
                await docker.networks.create(config)
            except DockerError as exc:
                if exc.status != 409:
                    raise
                standing = await self._listed_network(docker, name)
            else:
                return
        if standing is None or bridge_of(standing) != bridge:
            found = None if standing is None else bridge_of(standing)
            raise SandboxError(
                f"the engine's network {name!r} is not the {tier} tier's: its bridge is {found!r}, not {bridge!r}, "
                "which the provider's filter matches; remove that network from the engine"
            )

    async def _listed_network(self, docker: Any, name: str) -> dict[str, Any] | None:
        """The engine's listing of the network ``name``; ``None`` where none stands under it."""
        listed = await docker.networks.list(filters={"name": name})
        return next((network for network in listed if network["Name"] == name), None)

    async def _prepare_environment(
        self, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal, *, isolation: SandboxIsolation
    ) -> ReadyEnvironment:
        """``definition``'s image as given, or the image built for ``cache_key`` where the engine holds none yet."""
        settings = self._settings()
        docker = await self._engine.client()
        if definition.image is not None:
            await self._ensure_image(docker, definition.image, settings.pull_policy)
            return ReadyEnvironment(mount=None, provider_ref={"image": definition.image})
        tag = environment_tag(cache_key)
        image_id = await self._image_id(docker, tag)
        if image_id is None:
            await self._build_environment(docker, definition, cache_key, renew)
            image_id = await self._image_id(docker, tag)
            if image_id is None:
                raise SandboxError(
                    f"the build of the prepared environment {cache_key} ended with no image tagged {tag}"
                )
        return ReadyEnvironment(mount=environment_mount(definition), provider_ref={"image": image_id})

    async def _build_environment(
        self, docker: Any, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal
    ) -> None:
        """Build ``definition`` on the engine as the image of ``cache_key``, its ``RUN`` steps on the egress tier.

        The filter's check, the reach's second read and the build's post run in one hold of the
        filter's lock, released once the engine has accepted the build.
        """
        base_image = str(definition.base_image)
        await self._ready_engine("egress", base_image)
        context = build_context(environment_dockerfile(definition, await self._image_user(docker, base_image)))
        async with contextlib.AsyncExitStack() as build:
            async with self._filter_installed(docker) as reach:
                check_prepare_reach(definition, reach)
                async with self._engine.typed_errors():
                    response = await build.enter_async_context(
                        engine_response(
                            docker,
                            "build",
                            "POST",
                            params=build_params(cache_key, TIER_NETWORKS["egress"].name),
                            headers={"content-type": "application/x-tar"},
                            data=context,
                            timeout=aiohttp.ClientTimeout(total=None, sock_read=None),
                        )
                    )
            async with self._engine.typed_errors():
                await read_build_output(response.content, cache_key, renew)

    async def _image_user(self, docker: Any, name: str) -> str:
        """The user the engine's image ``name`` names; ``""`` where it names none."""
        async with self._engine.typed_errors():
            # An engine may leave the field out for an image that names no user.
            return (await docker.images.inspect(name))["Config"].get("User", "")

    async def _image_id(self, docker: Any, name: str) -> str | None:
        """The id of the engine's image ``name``; ``None`` where none stands under it."""
        async with self._engine.typed_errors():
            try:
                shown = await docker.images.inspect(name)
            except DockerError as exc:
                if exc.status != 404:
                    raise
                return None
        return str(shown["Id"])

    async def _environment_stands(self, cache_key: str, environment: ReadyEnvironment) -> bool:
        docker = await self._engine.client()
        return await self._image_id(docker, str(environment.provider_ref["image"])) is not None

    async def _remove_environment(self, cache_key: str) -> None:
        """Delete the image tag of ``cache_key``; one already gone is removed, and an image no build tagged is left."""
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            try:
                await docker.images.delete(environment_tag(cache_key))
            except DockerError as exc:
                if exc.status != 404:
                    raise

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
                await held.install(self._filter_writer(docker), reach)
        except SandboxError as failed:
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
        """The row id of each running session container.

        Raises :class:`~tai42_contract.sandbox.SandboxError` naming a container whose markers do not read.
        """
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            containers = await docker.containers.list(filters=label_filter(MARKER_NETWORK))
        running = (container for container in containers if container["State"] == "running")
        row_ids = (
            ComputeMarkers.from_text(container["Labels"] or {}, carrier=f"the session container {container.id}").row_id
            for container in running
        )
        return [row_id for row_id in row_ids if row_id is not None]

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        """Delete the session's container with its anonymous volume, then its way hosts' accepts; its volumes stay.

        A container gone, or one another delete is already removing, is the act done. Returns
        whether this call deleted it.
        """
        container_id = str(provider_ref["container"])
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            try:
                shown = await docker.containers.container(container_id).show()
            except DockerError as exc:
                if exc.status != 404:
                    raise
                return False
        labels = shown["Config"]["Labels"] or {}
        deleted = await self._delete_container(docker, container_id)
        if way_hosts_of(labels):
            held = await installed_filter(self._settings().host)
            async with held.lock:
                await self._remove_own_accepts(docker, container_id, labels)
        return deleted

    async def _delete_container(self, docker: Any, container_id: str) -> bool:
        async with self._engine.typed_errors():
            try:
                await docker.containers.container(container_id).delete(force=True, v=True)
            except DockerError as exc:
                if not _container_gone(exc):
                    raise
                return False
        return True

    async def _remove_own_accepts(self, docker: Any, container_id: str, labels: dict[str, str]) -> None:
        """Remove the accepts of the gone container ``container_id``, as its ``labels`` name them, where they name any.

        The caller holds the filter's lock. A failure is logged and the end stands: the engine gives
        no later container that MAC address, so accepts left standing grant nothing.
        """
        addresses = way_hosts_of(labels)
        if not addresses:
            return
        mac_address = labels[MARKER_MAC]
        try:
            await self._filter_writer(docker).run(own_accepts_removal_script(mac_address, addresses))
        except SandboxError:
            logger.exception(
                "the accepts of the removed container %s (MAC address %s) stand in the engine's filter: %s",
                container_id,
                mac_address,
                ", ".join(addresses),
            )

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        """Remove the durable volume of ``disk``; one already gone is removed."""
        docker = await self._engine.client()
        name = volume_name(workspace_key, disk)
        async with self._engine.typed_errors():
            try:
                volume = await docker.volumes.get(name)
                # UNFORCED: the engine's own "volume in use" refusal is the cross-worker
                # reference guard — surface it, never retry with force.
                await volume.delete(force=False)
            except DockerError as exc:
                if exc.status != 404:
                    raise

    async def _list_objects(self) -> list[ProviderObject]:
        """The session containers that still stand, ``created`` or ``running``, and the built environment images.

        Never a volume or an unkeyed container. A session container in any other state, as the one
        list call reads it, no longer stands: it is removed by its id there, logged at warning naming
        its key where this call removed it, and not listed; one whose removal fails is listed with the failure.
        """
        docker = await self._engine.client()
        async with self._engine.typed_errors():
            images = await docker.images.list(
                filters={"reference": [ENVIRONMENT_REPOSITORY], "label": [MARKER_ENVIRONMENT]}
            )
            containers = await docker.containers.list(all="true", filters=label_filter(MARKER_WORKSPACE))
        listed: list[ProviderObject] = [
            ListedEnvironment(cache_key=image["Labels"][MARKER_ENVIRONMENT]) for image in images
        ]
        for container in containers:
            markers = ComputeMarkers.from_text(
                container["Labels"] or {}, carrier=f"the session container {container.id}"
            )
            ref: ProviderRef = {"container": container.id}
            state = container["State"]
            failure: SandboxError | None = None
            if state not in _STANDING_STATES:
                failure = await remove_fallen_compute(
                    lambda ref=ref: self._destroy_compute(ref),
                    owner=markers.owner,
                    descriptor=container.id,
                    why=f"its state is {state}",
                )
                if failure is None:
                    continue
            listed.append(
                ListedCompute(
                    workspace_key=markers.workspace_key,
                    durability=markers.durability,
                    row_id=markers.row_id,
                    provider_ref=ref,
                    removal_failure=failure,
                )
            )
        return listed


# Plain call (not decorator) so ``DockerSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(DockerSandbox)
