"""The soft config reload — build and swap a fresh serving epoch from an env and a manifest."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from tai42_skeleton.app.discarded_build import is_discarded_build_failure, state_discarded_build
from tai42_skeleton.app.lifecycle.state import LifecycleState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tai42_contract.config.manager import ConfigManager

    from tai42_skeleton.app.bus.worker_bus import WorkerBus
    from tai42_skeleton.config.deployment_env import DeploymentOwnership
    from tai42_skeleton.manifest import Manifest


def stored_env(config_manager: "ConfigManager") -> dict[str, str]:
    """The persisted env; a store never written is empty, and one that cannot be read raises."""
    try:
        return config_manager.read_env()
    except FileNotFoundError:
        return {}


def awaiting_respawn() -> list[str]:
    """The recycle-class env keys whose effective value differs from the value this process bound them under.

    A key is bound at boot, or when the plugin that declares it was loaded; a pooled resource of
    this process was built under the bound value, so the key takes effect only when the process is
    respawned. Classified by the live settings registry. Names only, sorted.
    """
    from tai42_kit.settings import respawn_class_env_drift

    from tai42_skeleton.config.boundary import EnvKeyClasses

    classes = EnvKeyClasses()
    return sorted(key for key in respawn_class_env_drift() if classes.reload_class(key) == "recycle")


class ConfigReloadMixin(LifecycleState):
    """The soft config-reload lifecycle step: build and swap a fresh serving epoch in place."""

    async def _reload_config(self) -> dict[str, Any]:
        """Soft restart: reload from the persisted env and manifest (:meth:`_reload_from`).

        The env is applied under the fleet's deployment ownership, read from the bus census on
        the serving loop (a census the bus cannot answer is judged by the fleet's names last read,
        logged): a stored key any worker's deployment sets is not applied. A store whose env was
        never written is an empty env, as at boot.
        """
        env = stored_env(self._config_manager)

        from tai42_skeleton.config.deployment_env import resolve_deployment_ownership
        from tai42_skeleton.manifest.refusals import read_configured_manifest

        ownership = await resolve_deployment_ownership(self._require_reload_bus(), "reload_config")
        return await self._reload_from(env, lambda: read_configured_manifest(self._config_manager), ownership=ownership)

    async def _reload_from(
        self,
        env: Mapping[str, str],
        read_manifest: "Callable[[], Manifest]",
        *,
        ownership: "DeploymentOwnership",
        persist: "Callable[[], object] | None" = None,
        settled: "Callable[[], Awaitable[None]] | None" = None,
    ) -> dict[str, Any]:
        """Build a FRESH serving epoch from the env and the manifest handed in, and swap it in atomically.

        ``read_manifest`` runs once ``env`` is applied. Neither is read from the store here,
        so a config that is not stored yet can be built: ``persist`` stores it over the proven
        build, right before the swap, and ``settled`` is awaited right after it, before the
        previous generation is retired. An error ``persist`` raises discards the build and is raised
        as itself.
        Env refresh + settings reset + registry rebuild + fresh serving surface + retire of the
        previous generation, all in the one ``build_and_swap_epoch`` primitive. Heavy but
        in-process — no pod restart. A reload-added router serves after the swap (the epoch's
        fresh FastMCP snapshots the new route table); a failed build keeps the old epoch serving
        untouched. A process that is not a bus member has no serving surface to swap into: it
        builds the same epoch and discards it (``build_and_discard_epoch``).

        The build's fresh FastMCP lifespan is loop-affine, so the swap runs ON the
        serving loop: the body runs under ``reload_gate.run``, which runs it there from
        whatever loop its door is driven on. The rebuild's synchronous steps (the module re-imports) hold the
        serving loop while they run: health and readiness probes, MCP keepalives, in-flight
        streams and the generation's timers pause until each returns. The worker-bus
        heartbeat runs on its own thread and does not pause, except under a process prelude,
        where it is a task of the serving loop and pauses with it.

        The result ``{"status", "env_keys", "awaiting_respawn"}`` states, as a fact, the
        recycle-class keys whose value now differs from the one this process bound them under —
        at boot, or when the plugin that declares them was loaded (:func:`awaiting_respawn`): the
        soft restart carries every hot key in place, and a pooled resource of this process still
        runs on the bound value of those keys. The operation that started the reload judges the
        fact — it alone knows whether a respawn follows. A build refused and discarded before its
        swap (:func:`~tai42_skeleton.app.discarded_build.is_discarded_build_failure`) re-raises its
        failure carrying the same measurement, taken after the discard
        (:func:`~tai42_skeleton.app.discarded_build.state_discarded_build`): the previous epoch keeps
        serving under the env the discard restored, and the drift standing there is what the
        worker's ``failed`` reply states. Any other failure is re-raised as it is.
        """
        from tai42_skeleton.app.epoch_build import build_and_discard_epoch, build_and_swap_epoch

        build = build_and_swap_epoch if self._require_reload_bus().identity.member else build_and_discard_epoch
        try:
            await build(env, ownership=ownership, read_manifest=read_manifest, persist=persist, settled=settled)
        except Exception as failure:
            if is_discarded_build_failure(failure):
                state_discarded_build(failure, awaiting_respawn())
            raise
        return {"status": "ok", "env_keys": len(env), "awaiting_respawn": awaiting_respawn()}

    def _require_reload_bus(self) -> "WorkerBus":
        if self._bus is None:
            raise RuntimeError("a config reload ran before the worker bus was built")
        return self._bus
