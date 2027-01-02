"""The build of a new serving generation, and the swap that makes it the live one.

A reload builds a NEW epoch (:class:`~tai42_skeleton.app.epoch.Epoch`)
off to the side under a proposed env and a proposed manifest, persists that config where the
caller hands its store call and — only if both succeed — swaps the epoch in atomically (the ASGI
dispatch slot plus the current-epoch pointer) and retires the previous one. A failed build is DISCARDED with zero
mutation of the live epoch and the process outside the generation put back as it stood before the build
(:mod:`~tai42_skeleton.app.process_before`), so the old epoch keeps serving.
The one build has two endings: a bus member swaps it in (:func:`build_and_swap_epoch`);
a process that is not a bus member (a job child a backend worker forked) has no
serving surface to swap into and discards the proven build
(:func:`build_and_discard_epoch`), so the env and the manifest are proven to build there too. The
stored env a build applies and a discard restores is kept by
:mod:`~tai42_skeleton.app.applied_env`.

FORK INVARIANT (canonical statement in ``tai42_kit.fork_gate``): the build's
``rebuild`` step re-imports the manifest modules (``tai42_skeleton.app.importer``), so while
a build runs no backend child may be FORKED and no in-process job may RUN — a child
forked mid-reimport deadlocks on an inherited ``importlib`` per-module lock. Every route
into a build goes through ``reload_gate.run(..., reimports=True)``, which holds
``tai42_kit.fork_gate``'s exclusive side against a backend's job span and awaits the build
on the serving loop. A build reached by any other route must take that same
exclusive side.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tai42_kit.client_epoch import advance_client_epoch, current_client_epoch
from tai42_kit.settings.cache_registry import restamp_settings_born_after, settings_birth_mark
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

from tai42_skeleton.app import epoch_defaults
from tai42_skeleton.app.applied_env import apply_env_and_reset_settings
from tai42_skeleton.app.discarded_build import mark_discarded_build
from tai42_skeleton.app.epoch import Epoch, _swap, building
from tai42_skeleton.app.epoch_retire import retire_epoch
from tai42_skeleton.app.process_before import ProcessBefore
from tai42_skeleton.app.reload_gate import reload_gate

if TYPE_CHECKING:
    from starlette.types import ASGIApp

    from tai42_skeleton.config.deployment_env import DeploymentOwnership
    from tai42_skeleton.manifest import Manifest

# The build's records log under the name of the module of the epoch it builds.
logger = logging.getLogger("tai42_skeleton.app.epoch")


async def _outside_any_request[T](step: Callable[[], Awaitable[T]], *, builds: Epoch | None = None) -> T:
    """Await ``step`` in a task that starts from no request's context.

    A task copies the context it is created in. A door-driven reload runs inside the
    request that drove it, whose context carries that request (and through its scope the
    retiring generation's app) and its caller's identity. The new generation's long-lived
    tasks — its FastMCP lifespan supervisor and its periodic loops — are created in the
    steps run through here, so they start from no request's context, the same on every
    door. The step is still the re-import's own work, so it starts from the reload gate's
    :meth:`~tai42_skeleton.app.reload_gate.ReloadGate.step_context`: a fork it makes while the rebuild
    holds the gate is the rebuild's own and does not wait on it. The tasks it creates outlive
    the rebuild and the job that may have driven it, so the context carries no job span:
    a span or a fork they make later is one of their own.

    When ``builds`` is given, the step is the build of that epoch (:func:`building`): a
    serving-core read in it, and in every task it creates without a fresh context, resolves
    the generation under construction. Without it the step's reads resolve the live generation.
    """

    async def _step() -> T:
        if builds is None:
            return await step()
        with building(builds):
            return await step()

    return await asyncio.create_task(_step(), context=reload_gate.step_context())


@dataclass
class _EpochBuild:
    """A generation built off to the side: the epoch, its serving handle, and what a discard puts back."""

    epoch: Epoch
    serving_app: ASGIApp
    settings_mark: Any
    before: ProcessBefore


async def _build_epoch(
    proposed_env: Mapping[str, str],
    ownership: DeploymentOwnership,
    read_manifest: Callable[[], Manifest],
    rebuild: Callable[[Epoch, Manifest], Awaitable[Any]] | None,
    build_serving_app: Callable[[Epoch], Awaitable[ASGIApp]] | None,
) -> _EpochBuild:
    """Build a fresh generation from a proposed config OFF TO THE SIDE, with zero mutation of the live epoch.

    Snapshots ``os.environ``, applies ``proposed_env`` (removed-key reconciled) and clears the
    settings accessor cache so the build reads it, opens a staged generation for every
    per-generation global, reads the manifest with ``read_manifest`` (its ``!ENV`` markers resolve
    under that env), then runs ``rebuild`` with it and ``build_serving_app``. All of it
    runs before the client epoch advances. A failure is discarded (:func:`_discard_build`) with the
    ERROR line and re-raised, marked as a discarded build's failure once the discard completed
    (:func:`~tai42_skeleton.app.discarded_build.mark_discarded_build`); the applied env stays live
    on success, for the caller's ending.
    """
    from tai42_skeleton.app.registry_staging import begin_staging_all

    rebuild = rebuild or epoch_defaults.default_rebuild
    build_serving_app = build_serving_app or epoch_defaults.default_build_serving_app

    before = ProcessBefore.taken()
    new_epoch = Epoch(number=current_client_epoch())
    try:
        apply_env_and_reset_settings(proposed_env, ownership)
        # Every settings instance read from here on is read under the proposed env for the
        # generation being built; the mark lets a commit stamp them with its epoch.
        settings_mark = settings_birth_mark()
        # Open a staged generation for every per-generation global, so ``start()`` and the
        # epoch handlers populate the generation being built and the live epoch's globals
        # stay untouched until a commit.
        begin_staging_all()
        manifest = read_manifest()
        await _outside_any_request(lambda: rebuild(new_epoch, manifest), builds=new_epoch)
        serving_app = await _outside_any_request(lambda: build_serving_app(new_epoch), builds=new_epoch)
        if new_epoch._surface is None:
            new_epoch.record_serving_surface(serving_app)
    except BaseException as failure:
        logger.error(
            "epoch build failed under the proposed env — discarded; the previous epoch keeps serving",
            exc_info=True,
        )
        await _discard_build(new_epoch, before)
        mark_discarded_build(failure)
        raise
    return _EpochBuild(new_epoch, serving_app, settings_mark, before)


async def _discard_build(new_epoch: Epoch, before: ProcessBefore) -> None:
    """Discard a generation built off to the side; the live epoch keeps serving with zero mutation.

    Drops every staged generation and puts the process outside the generation back as it stood
    ``before`` the build. A module it imported first stays cached outside the packages put back; the
    next build that loads its package registers its groups again
    (:func:`~tai42_kit.settings.register_settings_again`). A lifespan the build entered belongs to
    the discarded generation and is closed with it.
    """
    from tai42_skeleton.app.registry_staging import abort_staging_all
    from tai42_skeleton.tools.binding.surface import bump_tool_surface_generation

    abort_staging_all()
    # The listed tool set reverts to the live core's: a cache filled in the build's own work
    # from the core under construction never matches again.
    bump_tool_surface_generation()
    before.put_back()
    await new_epoch.close_transports()


async def _persist_build(build: _EpochBuild, persist: Callable[[], object] | None) -> None:
    """Run ``persist`` over the proven ``build``; an error it raises discards the build and is raised as itself."""
    if persist is None:
        return
    try:
        persist()
    except BaseException:
        await _discard_build(build.epoch, build.before)
        raise


async def build_and_discard_epoch(
    proposed_env: Mapping[str, str],
    *,
    ownership: DeploymentOwnership,
    read_manifest: Callable[[], Manifest],
    persist: Callable[[], object] | None = None,
    settled: Callable[[], Awaitable[None]] | None = None,
    rebuild: Callable[[Epoch, Manifest], Awaitable[Any]] | None = None,
    build_serving_app: Callable[[Epoch], Awaitable[ASGIApp]] | None = None,
) -> None:
    """Prove a proposed config builds a serving epoch, then discard the build; the live epoch is untouched.

    The ending a process that is not a bus member gives a build (a job child a
    backend worker forked has no serving surface to swap into): the same build
    :func:`build_and_swap_epoch` runs, discarded on success exactly as a failed build is, so the
    env and the manifest ``read_manifest`` answers are proven to build. A failure is discarded, logged at
    ERROR and re-raised; a success is logged at INFO. ``persist`` runs over the proven build and
    ``settled`` once it is discarded, as :func:`build_and_swap_epoch` runs them before and after its swap.
    """
    build = await _build_epoch(proposed_env, ownership, read_manifest, rebuild, build_serving_app)
    await _persist_build(build, persist)
    await _discard_build(build.epoch, build.before)
    logger.info("epoch built under the proposed env and discarded: this process is not a bus member and swaps nothing")
    if settled is not None:
        await settled()


async def build_and_swap_epoch(
    proposed_env: Mapping[str, str],
    *,
    ownership: DeploymentOwnership,
    read_manifest: Callable[[], Manifest],
    persist: Callable[[], object] | None = None,
    settled: Callable[[], Awaitable[None]] | None = None,
    rebuild: Callable[[Epoch, Manifest], Awaitable[Any]] | None = None,
    build_serving_app: Callable[[Epoch], Awaitable[ASGIApp]] | None = None,
    run_post_swap_handlers: Callable[[], Awaitable[None]] | None = None,
    drain_deadline: float | None = None,
) -> Epoch:
    """Build a fresh serving epoch from a proposed env and manifest and swap it in atomically.

    The caller hands the PROPOSED FULL env and the reader of the manifest explicitly — the build
    reads neither from the store — so a config that is not stored yet is built, and every
    settings read resolves under that env. ``read_manifest`` runs once the env is applied, so the
    manifest's ``!ENV`` markers resolve under it too. ``persist`` is the store call that makes the
    config the stored one, synchronous so that nothing runs between it and the swap: a config is
    stored only once it is proven and served only once it is stored. ``settled`` is awaited once the
    generation is swapped in, before the previous one is retired, whose drain can take long.

    Protocol:

    - snapshot ``os.environ``, apply ``proposed_env`` (removed-key reconciled), and
      clear the accessor cache with ``reset_all_settings`` so the build reads it;
    - read the manifest with ``read_manifest``;
    - build the new serving surface OFF TO THE SIDE — ``rebuild`` re-initialises the
      registries from that manifest, ``build_serving_app`` produces this generation's fresh dispatch
      handle and may record its serving surface on the epoch (when it records none, the
      handle it returns is the surface) — with ZERO mutation of the live epoch;
    - PERSIST: call ``persist``; an error it raises discards the build as a failed one is
      discarded and is raised as itself, unmarked;
    - SUCCESS: advance the client epoch, stamp the settings the build read with it, swap
      the dispatch slot and the current-epoch pointer together, await ``settled``, retire the
      previous generation (:func:`~tai42_skeleton.app.epoch_retire.retire_epoch`: periodic loops
      cancelled, in-flight work + supervisors drained, transports closed once the work
      that drives or waits on the reload gate has answered, retired pools closed, and its
      settings swept for stale-config leaks once its serving surface is collected),
      and run the post-swap handlers on THIS serving loop. A cancel that arrives after the
      swap is raised once ``settled``, the retire and the handlers have ended. The applied env STAYS live;
    - FAILURE: the half-built epoch is DISCARDED (a lifespan it entered is closed),
      ``os.environ`` is restored from the snapshot (restore-on-failure only,
      :func:`~tai42_skeleton.app.applied_env.restore_env`),
      the old epoch keeps serving untouched, and the build failure is re-raised loudly, marked
      as a discarded build's failure
      (:func:`~tai42_skeleton.app.discarded_build.is_discarded_build_failure`).

    The ``rebuild`` / ``build_serving_app`` / ``run_post_swap_handlers``
    seams default to the running app; injectable so the build/swap/discard contract is exercised in isolation.
    """
    from tai42_skeleton.app.registry_staging import commit_staging_all

    run_post_swap_handlers = run_post_swap_handlers or epoch_defaults.default_run_post_swap_handlers
    build = await _build_epoch(proposed_env, ownership, read_manifest, rebuild, build_serving_app)
    new_epoch, serving_app, settings_mark = build.epoch, build.serving_app, build.settings_mark
    await _persist_build(build, persist)

    retired = advance_client_epoch()
    new_epoch.number = current_client_epoch()
    # The build read its settings before its epoch was current; they belong to the new
    # generation, so the retire's sweep of ``retired`` judges only the previous generation's.
    restamp_settings_born_after(settings_mark)
    new_epoch.serving_app = serving_app
    # Promote every staged generation to committed in the same no-await stretch as the
    # dispatch-slot swap, so no request ever sees a mix of the old and new generations.
    commit_staging_all()
    old_epoch = _swap(new_epoch)

    async def _finish_swap() -> None:
        try:
            if settled is not None:
                await settled()
        finally:
            await retire_epoch(old_epoch, retired, drain_deadline)
        # AFTER the retire cancelled the previous generation's loops, so a loop a handler starts
        # never overlaps the previous generation's.
        await _outside_any_request(run_post_swap_handlers)

    # The new generation serves from the swap on: a cancel of the reload that comes now is
    # raised once its loops run.
    await finish_through_cancellation(_finish_swap(), what="the retire of the previous serving epoch")
    return new_epoch
