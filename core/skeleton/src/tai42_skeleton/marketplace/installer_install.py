"""The install, uninstall, and preview flows of the marketplace installer.

:class:`_InstallFlow` orders ``preview`` / ``install`` / ``uninstall`` as
abort-on-any-step sequences with an explicit reverse unwind, delegating each concern to
a sibling module (``locks``, ``candidate``, ``resolve``, ``environments``, ``manifest_apply``,
``env_apply``, ``route_preflight``, ``notes``, ``unwind``, ``cancel_hold``). It inherits
the shared config, pip and plugins-directory seams from
:class:`~tai42_skeleton.marketplace.installer_base._InstallerBase`.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.plugins import PluginSpec

from tai42_skeleton.config.service.results import ApplyResult
from tai42_skeleton.marketplace import (
    connector_rules,
    env_apply,
    manifest_apply,
    notes,
    provides,
    resolve,
    route_preflight,
)
from tai42_skeleton.marketplace import routes as routes_mod
from tai42_skeleton.marketplace.cancel_hold import run_to_end
from tai42_skeleton.marketplace.candidate import refuse_candidate, resolve_candidate
from tai42_skeleton.marketplace.environments.change import OperationChange
from tai42_skeleton.marketplace.environments.targets import place_row
from tai42_skeleton.marketplace.errors import InstallStateError
from tai42_skeleton.marketplace.installer_base import _InstallerBase
from tai42_skeleton.marketplace.manifest_patch import ProvidesUndo, apply_provides, brought_names, remove_provides
from tai42_skeleton.marketplace.operation_roll import guarded_operation
from tai42_skeleton.marketplace.pip import ensure_pip_available
from tai42_skeleton.marketplace.skill_files import (
    WrittenSkillFolders,
    delete_skill_items,
    skill_names,
    write_skill_folders,
)
from tai42_skeleton.marketplace.store import InstallRecord
from tai42_skeleton.operations._broadcast import FleetBroadcastError


class _InstallFlow(_InstallerBase):
    """Install, uninstall, and preview marketplace plugins with abort-and-unwind."""

    # -- preview ------------------------------------------------------------

    async def preview(
        self,
        ref: str,
        version: str | None = None,
        *,
        route_mounts: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Resolve a candidate install/update and report its routes and env picture without any change.

        No pip, no manifest, no store write. A version the install, or for an installed plugin
        the update, refuses to take (:func:`~tai42_skeleton.marketplace.candidate.resolve_candidate`,
        :func:`~tai42_skeleton.marketplace.candidate.refuse_candidate`) and an unknown-item
        override raise as they do there. Missing settings, routes that cannot mount (a collision,
        a public route under a reserved prefix) and public routes awaiting acceptance are reported
        in the answer.
        """
        existing = await self._store.get(ref)
        listing = resolve.listing_for_resolve(ref, existing)
        candidate = await resolve_candidate(self._registry, listing, existing, version)
        svc = self._svc()
        await refuse_candidate(
            candidate.spec,
            None if existing is None else resolve.spec_from_row(existing),
            svc.read_manifest_document(),
            self._plugins_dir,
            self._name_holders,
        )
        return route_preflight.build_route_preview(
            candidate.spec,
            candidate.version,
            route_mounts,
            existing,
            owned_routes=self._owned_routes,
            reserved_prefixes=self._reserved_prefixes,
            effective_env=svc.effective_env({}, await svc.deployment_ownership("marketplace_install_preview")),
        )

    # -- install ------------------------------------------------------------

    async def install(
        self,
        ref: str,
        version: str | None = None,
        *,
        env: dict[str, str] | None = None,
        secret_keys: list[str] | None = None,
        route_mounts: dict[str, str] | None = None,
        accept_public_routes: bool = False,
    ) -> dict[str, Any]:
        """Install a marketplace plugin, aborting and unwinding on any failure.

        Ordered steps: not-installed + pip pre-flight; resolve the pinned version
        (the ONE pinning call, advisory/spec/contract checks included); collision +
        declared-route pre-flight BEFORE pip; build the plugin's environment (the layer
        rebuilt with it, or its own server environment) beside the one in use and swap it
        in; plugin migrations; write each ``skill`` item's files as its version's folder of
        stored files; write the attribution row; patch the manifest through the one door and
        reload, each route mounted where the row says; delete the unused builds; then, with the
        fleet key downgraded to shared, roll the fleet recycle the change owes
        (:func:`guarded_operation`), so a worker it restarts verifies the finished install.

        ``env`` / ``secret_keys`` land in the env store in the SAME combined
        transaction as the provides entry, for any plugin;
        ``route_mounts`` remaps a route-carrying item's base and any public route
        requires ``accept_public_routes`` — both checked BEFORE pip, as is a ``skill`` item on a
        deployment that keeps no stored files. Each step past
        the swap unwinds on failure: the environment pointed back, the row deleted, the config put back,
        the new build deleted once every worker serves from the previous one again. A config that cannot go
        back points the environment forward and writes the row again (a failed unwind →
        :class:`InstallUnwindError`). A cancellation while
        the migrations run swaps the environment back; one that lands while the change is written waits for that write
        to end whole — complete, or unwound when it fails — and then propagates.
        """
        async with guarded_operation(self._fleet_lock, self._svc, change=f"the install of {ref}") as operation:
            receipt = await self._install_locked(ref, version, env, secret_keys, route_mounts, accept_public_routes)
        receipt["reload"] = operation.settled(receipt["reload"])
        return receipt

    async def _install_locked(
        self,
        ref: str,
        version: str | None,
        env: dict[str, str] | None,
        secret_keys: list[str] | None,
        route_mounts: dict[str, str] | None,
        accept_public_routes: bool,
    ) -> dict[str, Any]:
        """Order the install steps under the held lock.

        Guards, resolve and refuse the candidate, env pre-check, route pre-flight, then the
        package steps and the commit.
        """
        existing = await self._store.get(ref)
        listing = resolve.listing_for_resolve(ref, existing)
        if existing is not None:
            raise InstallStateError(f"{ref} is already installed (version {existing.version}); use update")

        candidate = await resolve_candidate(self._registry, listing, None, version)
        resolved, spec, source, pinned_version = (
            candidate.resolved,
            candidate.spec,
            candidate.source,
            candidate.version,
        )
        await refuse_candidate(spec, None, self._svc().read_manifest_document(), self._plugins_dir, self._name_holders)

        # Early, readable env pre-check before any pip work: a required var neither
        # supplied, stored, nor in the process env fails now, naming it.
        env_apply.precheck_required_env(self._cm(), spec, env)

        # Declared-route pre-flight BEFORE pip: an install requires acceptance of
        # every public row (no prior approval), and no route may clash with an
        # already-owned one. Persisted route_mounts cover every route-carrying item.
        resolved_mounts, resolved_route_list = route_preflight.route_preflight(
            spec,
            route_mounts,
            accept_public_routes,
            prior=None,
            exclude_ref=None,
            approved_public=None,
            owned_routes=self._owned_routes,
            reserved_prefixes=self._reserved_prefixes,
        )

        change = await self._package_steps(
            ref, None, spec, source, resolved, pinned_version, subject=f"cannot install {ref} {pinned_version}"
        )
        # A cancellation landing while the change is written waits for the commit to end whole.
        apply_result, environment_notes = await run_to_end(
            self._commit_install(
                ref,
                pinned_version,
                spec,
                source,
                resolved,
                resolved_mounts,
                env,
                secret_keys,
                change,
            )
        )

        return {
            "ref": ref,
            "version": pinned_version,
            "package": spec.package,
            "advisories": resolve.require_list(resolved, "advisories"),
            "notes": [*notes.install_notes(spec), *notes.stored_env_notes(env), *environment_notes],
            "reload": apply_result,
            "pip_output": None if change is None else change.pip_output,
            "routes": routes_mod.mounted_rows(resolved_route_list),
        }

    async def _commit_install(
        self,
        ref: str,
        pinned_version: str,
        spec: PluginSpec,
        source: str,
        resolved: dict[str, Any],
        resolved_mounts: dict[str, str],
        env: dict[str, str] | None,
        secret_keys: list[str] | None,
        change: OperationChange | None,
    ) -> tuple[ApplyResult, list[str]]:
        """Write the skill folders and the attribution row, apply the manifest and env, then finish ``change``.

        The row is written before the apply, whose build reads each route-carrying item's mount
        base from it. A failure unwinds ``change``, the row, the config writes
        and the skill folders the install created. Once the apply lands the unused builds are deleted
        (:meth:`OperationChange.finish`); returns the change's result and the environment notes of
        that finish.
        """
        row_written = False
        # ``env_written`` records what the env write changes, so the unwind reverts exactly
        # that rather than blind-deleting a key.
        env_written = env_apply.EnvWrite()
        written_folders = WrittenSkillFolders()
        provides_undo: list[ProvidesUndo] = []

        async def record_row() -> None:
            await self._record_row(ref, pinned_version, spec, source, resolved, resolved_mounts)

        try:
            await write_skill_folders(spec, written_folders)
            await record_row()
            row_written = True
            holders = await self._name_holders(brought_names(spec))

            def mutator(document: dict[str, Any]) -> None:
                # The last run is the one that persists, so its undo is the one kept.
                provides_undo[:] = [apply_provides(document, spec, holders)]

            apply_result = await env_apply.apply_provides_change(
                self._svc(),
                spec,
                mutator,
                env=env,
                secret_keys=secret_keys,
                env_written=env_written,
            )
        except Exception as step_error:
            # The pipeline aborts a failed mutation with nothing persisted, so the manifest
            # needs restoring only when the change landed and its propagation failed.
            landed = isinstance(step_error, FleetBroadcastError)
            await self._unwind(
                step_error,
                landed=landed,
                change=change,
                restore_row=(lambda: self._store.delete(ref)) if row_written else None,
                rerecord_row=record_row,
                provides_undo=provides_undo[0] if landed else None,
                env_written=env_written,
                written_folders=written_folders,
            )
            raise
        return apply_result, [] if change is None else change.finish()

    # -- uninstall ----------------------------------------------------------

    async def uninstall(self, ref: str, *, wait_for_vendors: bool = False) -> dict[str, Any]:
        """Uninstall a marketplace-installed plugin — convergent and registry-free.

        Order: read the stored record (unknown ref → not-installed); reconstruct the spec
        from LOCAL truth; delete every installed version's folder of each ``skill`` item, all or
        none under the store's hold (a held file refuses the uninstall, nothing removed, and so
        does every stored file in a process no start armed to read the hold); for a packaged
        plugin, rebuild the layer without it and swap it in (an ``mcp-server`` package builds
        nothing and its ``current`` is withdrawn); unpatch the manifest through the one door and
        converge it the way this installer's door converges — the fleet reloads now, or the
        deployment loads it at its next start (a re-run re-attempts a prior failed deregister;
        skipped only for an all-env-selected plugin); end each shipped connector
        (:func:`~tai42_skeleton.marketplace.connector_rules.end_connectors`); drop the row; delete
        the unused builds, or the server package's whole environment; then, with the fleet key
        downgraded to shared, roll the fleet recycle the convergence owes
        (:func:`guarded_operation`). The skill folders' delete is the first removing step and
        nothing restores it: a later step failing leaves them gone. Every other step that can
        refuse or be swapped back runs before the connectors' end, which nothing restores. A
        failed deregister, connector's end or row delete points the environment back and
        re-raises, the row standing and whatever manifest change landed in place; a build the fleet
        was reloaded onto is kept until the next operation deletes it; re-running
        forward is the recovery. A cancellation that lands once the environment is swapped waits
        for the removal to end whole and then propagates.

        The credentials of the revoked connections are let go of at their vendors in the
        background, or, under ``wait_for_vendors``, before this returns: for a command whose
        process ends with it. The receipt's ``manifest_written`` says whether the manifest was
        written, its ``connectors_ended`` how many connections of each shipped connector this
        run revoked.
        """
        async with guarded_operation(self._fleet_lock, self._svc, change=f"the uninstall of {ref}") as operation:
            receipt = await self._uninstall_locked(ref, wait_for_vendors=wait_for_vendors)
        receipt["reload"] = operation.settled(receipt["reload"])
        return receipt

    async def connections_ended_by(self, ref: str) -> list[dict[str, Any]]:
        """How many connections an uninstall of ``ref`` revokes, of each connector the plugin ships."""
        return await connector_rules.count_connections(resolve.spec_from_row(await self._installed(ref)))

    async def _installed(self, ref: str) -> InstallRecord:
        row = await self._store.get(ref)
        if row is None:
            raise InstallStateError(f"{ref} is not installed", not_installed=True)
        return row

    async def _uninstall_locked(self, ref: str, *, wait_for_vendors: bool) -> dict[str, Any]:
        row = await self._installed(ref)
        spec = resolve.spec_from_row(row)
        await delete_skill_items(skill_names(spec))
        placed = place_row(row)
        change: OperationChange | None = None
        if placed is not None:
            if not placed.runs_as_server:
                ensure_pip_available()
            change = await self._prepare_environment(ref, placed, None, subject=f"cannot uninstall {ref} {row.version}")
            change.swap()
        # A cancellation landing while the removal is written waits for the commit to end whole.
        manifest_written, reload_result, connectors_ended, environment_notes = await run_to_end(
            self._commit_uninstall(ref, spec, change, wait_for_vendors=wait_for_vendors)
        )
        return {
            "ref": ref,
            "uninstalled": True,
            "manifest_written": manifest_written,
            "reload": reload_result,
            "notes": [*notes.uninstall_notes(spec), *environment_notes],
            "connectors_ended": connectors_ended,
        }

    async def _commit_uninstall(
        self, ref: str, spec: PluginSpec, change: OperationChange | None, *, wait_for_vendors: bool
    ) -> tuple[bool, ApplyResult | None, list[dict[str, Any]], list[str]]:
        """Deregister ``spec``, end the connectors it shipped, drop its row, finish ``change``.

        A failed step points ``change`` back and re-raises, the row and whatever manifest change landed
        standing; a build the fleet was reloaded onto is kept until the next operation deletes it.
        Returns whether the manifest was written, the deregister's convergence result, the
        ended connectors and the environment notes of the finish (:meth:`OperationChange.finish`).
        """
        manifest_written = False
        try:
            ends = await connector_rules.read_connector_ends(spec)
            manifest_written, reload_result = await self._deregister(spec)
            connectors_ended = await connector_rules.end_connectors(ends, wait=wait_for_vendors)
            await self._store.delete(ref)
        except Exception as step_error:
            await self._unwind(
                step_error,
                landed=manifest_written or isinstance(step_error, FleetBroadcastError),
                change=change,
                restore_row=None,
                rerecord_row=None,
                provides_undo=None,
                env_written=None,
                written_folders=None,
            )
            raise
        return manifest_written, reload_result, connectors_ended, [] if change is None else change.finish()

    async def _deregister(self, spec: PluginSpec) -> tuple[bool, ApplyResult | None]:
        """Persist the manifest without ``spec``'s entries and converge it the way this door converges.

        Returns whether the manifest was written and the convergence's result: ``None`` when
        nothing was written (every provide is env-selected) or when the door's convergence is
        the deployment's next start.
        """
        changed = remove_provides(self._svc().read_manifest_document(), spec)
        if changed or provides.has_manifest_provides(spec):
            # The write runs even when nothing changed now but the spec targets manifest
            # fields, so a prior run's failed deregister is re-attempted (idempotent).
            def mutator(document: dict[str, Any]) -> None:
                remove_provides(document, spec)

            persisted = await manifest_apply.persist_composed(self._svc(), mutator)
            return True, await self._converge(self._svc(), persisted)
        # A plugin whose provides are all env-selected wrote no manifest entry, so there is
        # nothing to deregister — no write, no convergence.
        return False, None
