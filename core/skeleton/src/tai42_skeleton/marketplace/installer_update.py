"""The update and upgrade-all flows of the marketplace installer.

:class:`_UpdateFlow` orders ``update`` (an install of the new version with the same
pre-flights, in one manifest read-modify-write) and ``upgrade_all`` (every installed
plugin to its latest compatible version under one lock hold) as abort-on-any-step
sequences with an explicit reverse unwind, delegating each concern to a sibling module.
It inherits the shared config, pip and plugins-directory seams from
:class:`~tai42_skeleton.marketplace.installer_base._InstallerBase`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from tai42_contract.plugins import PluginSpec
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.config.recycle_roll import RollOutcome
from tai42_skeleton.config.service.results import ApplyResult, joined_span_release_errors
from tai42_skeleton.marketplace import env_apply, notes, resolve, route_preflight
from tai42_skeleton.marketplace import routes as routes_mod
from tai42_skeleton.marketplace.cancel_hold import run_to_end
from tai42_skeleton.marketplace.candidate import no_newer_version, refuse_candidate, resolve_candidate
from tai42_skeleton.marketplace.compat import UpgradeOutcome, running_contract_version, update_targets
from tai42_skeleton.marketplace.environments.change import OperationChange
from tai42_skeleton.marketplace.environments.targets import place_row
from tai42_skeleton.marketplace.errors import InstallStateError, InstallUnwindError, PipFailedError
from tai42_skeleton.marketplace.installer_base import _InstallerBase
from tai42_skeleton.marketplace.manifest_patch import ProvidesUndo, brought_names, update_provides
from tai42_skeleton.marketplace.operation_roll import guarded_operation
from tai42_skeleton.marketplace.skill_files import (
    WrittenSkillFolders,
    delete_skill_items,
    skill_names,
    write_skill_folders,
)
from tai42_skeleton.marketplace.store import InstallRecord
from tai42_skeleton.operations._broadcast import FleetBroadcastError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UpgradeAllReport:
    """An upgrade-all batch's per-ref report entries and the one fleet recycle roll the batch ran.

    ``roll`` is ``None`` when no ref's change reloaded the config.
    """

    results: list[dict[str, Any]]
    roll: RollOutcome | None


def _upgrade_row(
    ref: str, outcome: UpgradeOutcome, detail: str, span_release_error: str | None = None
) -> dict[str, Any]:
    """One ref's upgrade-all report entry.

    ``span_release_error`` names the failed releases of the config writes the ref landed, each
    by what failed to release, joined in write order — an upgraded ref's manifest write, or a
    failed ref's forward write and its unwind's restoring write (``None`` when each released, or
    the ref wrote nothing).
    """
    return {"ref": ref, "outcome": outcome, "detail": detail, "span_release_error": span_release_error}


class _UpdateFlow(_InstallerBase):
    """Update and batch-upgrade marketplace plugins with abort-and-unwind."""

    # -- update -------------------------------------------------------------

    async def update(
        self,
        ref: str,
        version: str | None = None,
        *,
        env: dict[str, str] | None = None,
        secret_keys: list[str] | None = None,
        route_mounts: dict[str, str] | None = None,
        accept_public_routes: bool = False,
    ) -> dict[str, Any]:
        """Update an installed plugin to the newest compatible version, or to the named one.

        An install of the new version with the same pre-flights, in one manifest
        read-modify-write.

        Order: read the stored record, parsing the ref before the not-installed check, so an
        unparseable ref is never a phantom 404; take the old spec and pin from the record; resolve the
        target (none named and none newer → state error, target == installed → state error, a
        ``skill`` item on a deployment that keeps no stored files refused, a delivery-form switch
        refused); pip pre-flight for a packaged target; collision pre-flight
        for the NEW spec against the manifest with the OLD entries removed in memory (a rename
        must not self-collide); ``route_mounts``
        remap keeping surviving items' stored bases; delete every installed version's folder of
        each ``skill`` item the new version no longer provides, all or none under the store's
        hold; build the plugin's environment with the new pin (the layer rebuilt whole, or a
        fresh server environment) beside the one in use and swap it in — nothing is
        uninstalled; plugin migrations; write each ``skill`` item's new version folder, keeping
        every folder already there; upsert the row; one pipeline apply removing the old entries
        and applying the new, its build mounting each route where the row says; delete the unused
        builds; then, with the fleet key downgraded to shared, roll the fleet recycle the change
        owes (:func:`guarded_operation`), so a worker it restarts verifies the finished update.
        A cancellation while the migrations run swaps the environment back; one that
        lands while the change is written waits for that write to end whole — complete, or
        unwound when it fails — and then propagates.

        A failure after the swap unwinds in order — make the build that served the OLD pin current
        again, put the old row back, reverse the provides swap and the env write in one write, delete
        the new build once every worker serves from the previous one again, then the skill folders the
        update created. A config that cannot go back points the environment and the row forward again. A
        failed sub-step escalates to :class:`InstallUnwindError`. A dropped skill item's
        deleted folders are not restored: its entry stands naming no folder, and re-running the
        update forward is the recovery.
        """
        async with guarded_operation(self._fleet_lock, self._svc, change=f"the update of {ref}") as operation:
            # A failed update answers non-2xx, so the release errors its landed writes collect
            # are not part of its answer (each failed release is logged at ERROR by the span).
            receipt = await self._update_locked(
                ref, version, env, secret_keys, route_mounts, accept_public_routes, landed_release_errors=[]
            )
        receipt["reload"] = operation.settled(receipt["reload"])
        return receipt

    async def _update_locked(
        self,
        ref: str,
        version: str | None,
        env: dict[str, str] | None,
        secret_keys: list[str] | None,
        route_mounts: dict[str, str] | None,
        accept_public_routes: bool,
        *,
        landed_release_errors: list[str | None],
    ) -> dict[str, Any]:
        """Order the update steps under the held lock.

        Guards, resolve and refuse the candidate, env pre-check, route pre-flight, the dropped
        skill items' delete, then the package steps and the commit. When
        the commit fails after config writes landed, ``landed_release_errors`` receives their span
        release errors in write order (see :meth:`_commit_update`); a success returns them on
        ``reload``.
        """
        row = await self._store.get(ref)
        listing = resolve.listing_for_resolve(ref, row)
        if row is None:
            raise InstallStateError(f"{ref} is not installed", not_installed=True)
        old_spec = resolve.spec_from_row(row)

        candidate = await resolve_candidate(self._registry, listing, row, version)
        resolved, new_spec, source, pinned_version = (
            candidate.resolved,
            candidate.spec,
            candidate.source,
            candidate.version,
        )
        await refuse_candidate(
            new_spec, old_spec, self._svc().read_manifest_document(), self._plugins_dir, self._name_holders
        )

        # Early, readable env pre-check before any pip work (mirrors install).
        env_apply.precheck_required_env(self._cm(), new_spec, env)

        # Declared-route pre-flight BEFORE pip: keep surviving items' stored bases,
        # collision-check excluding the plugin's OWN routes, and require acceptance
        # only for public rows NOT already approved in the installed version.
        resolved_mounts, resolved_route_list = route_preflight.route_preflight(
            new_spec,
            route_mounts,
            accept_public_routes,
            prior=row.route_mounts,
            exclude_ref=ref,
            approved_public=route_preflight.approved_public_of(row),
            owned_routes=self._owned_routes,
            reserved_prefixes=self._reserved_prefixes,
        )

        kept = set(skill_names(new_spec))
        await delete_skill_items([name for name in skill_names(old_spec) if name not in kept])

        change = await self._package_steps(
            row.ref,
            place_row(row),
            new_spec,
            source,
            resolved,
            pinned_version,
            subject=f"cannot update {row.ref} {pinned_version}",
        )
        # A cancellation landing while the change is written waits for the commit to end whole.
        apply_result, environment_notes = await run_to_end(
            self._commit_update(
                row,
                pinned_version,
                old_spec,
                new_spec,
                source,
                resolved,
                resolved_mounts,
                env,
                secret_keys,
                change,
                landed_release_errors=landed_release_errors,
            )
        )

        return {
            "ref": ref,
            "version": pinned_version,
            "package": new_spec.package,
            "advisories": resolve.require_list(resolved, "advisories"),
            "notes": [*notes.install_notes(new_spec), *notes.stored_env_notes(env), *environment_notes],
            "reload": apply_result,
            "pip_output": None if change is None else change.pip_output,
            "routes": routes_mod.mounted_rows(resolved_route_list),
        }

    async def _commit_update(
        self,
        row: InstallRecord,
        pinned_version: str,
        old_spec: PluginSpec,
        new_spec: PluginSpec,
        source: str,
        resolved: dict[str, Any],
        resolved_mounts: dict[str, str],
        env: dict[str, str] | None,
        secret_keys: list[str] | None,
        change: OperationChange | None,
        *,
        landed_release_errors: list[str | None],
    ) -> tuple[ApplyResult, list[str]]:
        """Write the new version's skill folders, commit the swap transactionally, then finish ``change``.

        Write each ``skill`` item's version folder, upsert ``row``'s row, then one combined
        remove-old+apply-new manifest/env apply, whose build reads each route-carrying item's
        mount base from the upserted row; unwind on failure, ``row`` put back and the skill folders
        the update created deleted among it. Once the apply lands the unused builds are deleted
        (:meth:`OperationChange.finish`); returns the change's result and the environment notes
        of that finish. A failure appends to ``landed_release_errors`` the span release error of
        the forward write (from the :class:`FleetBroadcastError` it raised after landing), then
        those of the unwind's restoring write (returned, or carried on the escalated
        :class:`InstallUnwindError`), and re-raises.
        """
        row_written = False
        env_written = env_apply.EnvWrite()
        written_folders = WrittenSkillFolders()
        provides_undo: list[ProvidesUndo] = []

        async def record_row() -> None:
            await self._record_row(row.ref, pinned_version, new_spec, source, resolved, resolved_mounts)

        try:
            await write_skill_folders(new_spec, written_folders)
            await record_row()
            row_written = True
            holders = await self._name_holders(brought_names(new_spec, old_spec))

            def mutator(document: dict[str, Any]) -> None:
                # The last run is the one that persists, so its undo is the one kept.
                provides_undo[:] = [update_provides(document, old_spec, new_spec, holders)]

            apply_result = await env_apply.apply_provides_change(
                self._svc(),
                new_spec,
                mutator,
                env=env,
                secret_keys=secret_keys,
                env_written=env_written,
            )
        except Exception as step_error:
            landed = isinstance(step_error, FleetBroadcastError)
            if landed:
                landed_release_errors.append(step_error.span_release_error)
            try:
                restore_release_error = await self._unwind(
                    step_error,
                    landed=landed,
                    change=change,
                    restore_row=(lambda: self._store.restore(row)) if row_written else None,
                    rerecord_row=record_row,
                    provides_undo=provides_undo[0] if landed else None,
                    env_written=env_written,
                    written_folders=written_folders,
                )
            except InstallUnwindError as unwind_failure:
                landed_release_errors.append(unwind_failure.span_release_error)
                raise
            landed_release_errors.append(restore_release_error)
            raise
        return apply_result, [] if change is None else change.finish()

    # -- upgrade-all --------------------------------------------------------

    async def upgrade_all(self) -> UpgradeAllReport:
        """Upgrade every installed plugin to its latest COMPATIBLE version under one lock hold.

        Held across the per-worker + fleet locks, returning one report entry per ref
        (``{ref, outcome, detail, span_release_error}`` with outcome ``upgraded`` /
        ``up-to-date`` / ``no-compatible-version`` / ``failed``). ``span_release_error`` names the
        failed releases of the config writes the ref landed, each by what failed to release,
        joined in write order — an ``upgraded`` ref's manifest write, or a ``failed`` ref's
        forward write and its unwind's restoring write — else ``None``. A per-ref failure
        NEVER aborts the batch — it is logged and reported so one broken ref never hides the rest.

        The fleet recycle decision over every reload the batch made — an upgrade's, or a failed
        one's unwind — runs ONCE, after the whole batch, with the fleet key downgraded to shared
        (:func:`guarded_operation`): a worker it restarts verifies the batch's finished rows, and
        the hold is never re-taken between refs, so no other operation runs inside the batch. The
        report carries that roll (``roll``, ``None`` when the batch reloaded nothing), whose
        ``self_exit_armed`` states whether the writer's own post-reply exit follows it.
        """
        async with guarded_operation(self._fleet_lock, self._svc, change="the upgrade-all batch") as operation:
            results = await self._upgrade_all_locked()
        return UpgradeAllReport(results=results, roll=operation.roll)

    async def _upgrade_all_locked(self) -> list[dict[str, Any]]:
        contract = running_contract_version()
        return [await self._upgrade_one(row, contract) for row in await self._store.list_installed()]

    async def _upgrade_one(self, row: InstallRecord, contract: str) -> dict[str, Any]:
        """One ref's upgrade attempt, resolved to its report entry.

        The target is picked from the registry's version rows (published + contract-compatible, the
        same computation the installed listing's ``update_available`` serves, so this upgrades
        exactly what that listing advertises); the move itself is the ordinary update flow against
        the picked pin.
        """
        listing = resolve.registry_listing(row)
        landed_release_errors: list[str | None] = []
        try:
            versions = await self._registry.versions(*listing)
            targets = update_targets(versions, installed_version=row.version, contract_version=contract)
            if targets.latest_compatible is None:
                detail = no_newer_version(targets, row.version, contract)
                logger.error("upgrade-all: %s has no compatible version — %s", row.ref, detail)
                return _upgrade_row(row.ref, "no-compatible-version", detail)
            if not targets.update_available:
                return _upgrade_row(row.ref, "up-to-date", no_newer_version(targets, row.version, contract))
            result = await self._update_locked(
                row.ref,
                targets.latest_compatible,
                None,
                None,
                None,
                False,
                landed_release_errors=landed_release_errors,
            )
            reload: ApplyResult = result["reload"]
            return _upgrade_row(row.ref, "upgraded", f"{row.version} -> {result['version']}", reload.span_release_error)
        except PipFailedError as exc:
            logger.exception("upgrade-all: upgrading %s failed; pip's output:\n%s", row.ref, exc.output)
            detail = f"{error_text(exc)}\n{exc.output_tail()}"
            return _upgrade_row(row.ref, "failed", detail, joined_span_release_errors(*landed_release_errors))
        except Exception as exc:
            # The explicit per-ref recovery path: logged with the traceback and
            # reported, so one broken ref never hides the rest of the batch.
            logger.exception("upgrade-all: upgrading %s failed", row.ref)
            return _upgrade_row(row.ref, "failed", error_text(exc), joined_span_release_errors(*landed_release_errors))
