"""Reverse a failed install, update or uninstall so that every worker serves what it served before it.

One rule gives the order. Every input a config build reads is put back before the build that judges the
reversal, and put forward again where that build is refused; what a build changes of its process its own
discard puts back; a new plugin build is deleted only once every worker is known to serve from the
previous one again.

A build reads three inputs: each plugin environment's ``current``, the attribution row (a route's mount
base) and the stored manifest and env. So ``current`` returns first to the builds in use before the
operation, the new ones kept, then the row goes back, then the manifest patch and the env write are reversed
in ONE write through the pipeline, each from what the write exclusion holds stored
(:func:`~tai42_skeleton.marketplace.manifest_patch.revert_provides`,
:func:`~tai42_skeleton.marketplace.env_apply.revert_env_plan`), so every edit another config door landed
meanwhile stands; its broadcast rebuilds every other worker under the same three. A refused write leaves
the manifest and env the operation stored, so ``current`` and the row go forward again beside them.

The new builds are deleted next, or kept where a worker may still serve from one: the next operation or
``tai marketplace rebuild`` deletes them. The skill folders the operation created go last, once no
restored manifest entry can name a folder that is not there. Any failed sub-step escalates to
:class:`InstallUnwindError`, naming what stands.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from tai42_skeleton.app.lifecycle.config_reload import stored_env
from tai42_skeleton.config.service.results import ApplyResult
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.marketplace import env_apply
from tai42_skeleton.marketplace.environments.change import OperationChange
from tai42_skeleton.marketplace.errors import ENVIRONMENT_PARTIALLY_CHANGED, InstallUnwindError
from tai42_skeleton.marketplace.manifest_patch import ProvidesUndo, revert_provides
from tai42_skeleton.marketplace.skill_files import WrittenSkillFolders, remove_created_folders
from tai42_skeleton.operations._broadcast import FleetBroadcastError

ENVIRONMENT_RESTORED = "the previous plugin environment was restored"
NEW_BUILD_KEPT = (
    "the new plugin build was kept, since not every worker is known to serve from the previous one again; the next "
    "install, update or uninstall of a packaged plugin, or 'tai marketplace rebuild', deletes it"
)

# What stands where the unwind stopped, by the step that failed.
_CHANGE_STANDS = "what the operation wrote stands; run it again or uninstall the plugin"
_CREATED_STANDS = "the change was undone; the plugin build and the skill folders it created were not all deleted"
_UNDO_NOT_CONVERGED = "the change was undone; not every worker is known to have loaded the config put back"


async def unwind_operation(
    step_error: BaseException,
    *,
    landed: bool,
    change: OperationChange | None,
    restore_row: Callable[[], Awaitable[object]] | None,
    rerecord_row: Callable[[], Awaitable[object]] | None,
    provides_undo: ProvidesUndo | None,
    env_written: env_apply.EnvWrite | None,
    written_folders: WrittenSkillFolders | None,
    svc: ConfigService,
    cm: Any,
) -> str | None:
    """Reverse an operation whose step after the environment swap failed or was cancelled.

    Makes the builds in use before ``change`` current again (``None`` when the operation changed no
    environment), puts the attribution row back as it was through ``restore_row`` (``None`` when the
    operation wrote no row), then reverses in one write the provides patch when it is to be reversed
    (``provides_undo`` is that patch's :class:`ProvidesUndo`, else ``None``) and the operation's env write
    ``env_written`` (:func:`_put_config_back`). A row or config that cannot go back stops the unwind there:
    ``change``'s builds are current again, a row already back is the operation's again through
    ``rerecord_row``, and the operation's change stands whole.

    ``landed`` is whether a config write of the operation was stored, so that a worker may serve from
    ``change``'s builds. They are deleted where none landed, or where every worker confirmed the
    write that put the config back; otherwise they are kept, which :data:`NEW_BUILD_KEPT` notes on the
    error raised. Last, the skill folders ``written_folders`` names as created are deleted (``None`` when
    the operation wrote none; :func:`~tai42_skeleton.marketplace.skill_files.remove_created_folders`). A
    config write that landed and whose propagation failed is undone to the end and then raised. A restored
    environment adds :data:`ENVIRONMENT_RESTORED` as a note on ``step_error``, which the caller re-raises.

    Returns the failed span release of the unwind's config write, ``None`` when it released or
    nothing was written. An escalated :class:`InstallUnwindError` carries the same where the write
    landed before the failure, a :class:`FleetBroadcastError` of the write itself (landed, then its
    propagation failed) included.
    """
    release_error: str | None = None
    not_converged: FleetBroadcastError | None = None
    environments = OperationChange([]) if change is None else change
    left = ENVIRONMENT_PARTIALLY_CHANGED
    try:
        environments.point_back()
        row_back = False
        put_back: ApplyResult | None = None
        try:
            if restore_row is not None:
                await restore_row()
                row_back = True
            put_back = await _put_config_back(svc, cm, provides_undo, env_written)
            release_error = None if put_back is None else put_back.span_release_error
        except FleetBroadcastError as propagation:
            not_converged, release_error = propagation, propagation.span_release_error
        except Exception:
            environments.point_forward()
            if row_back and rerecord_row is not None:
                await rerecord_row()
            left = _CHANGE_STANDS
            raise
        left = _CREATED_STANDS
        none_serves_new = not landed or (put_back is not None and put_back.fleet.ok)
        if none_serves_new:
            environments.delete_new()
        if written_folders is not None:
            await remove_created_folders(written_folders)
    except Exception as unwind_error:
        raise InstallUnwindError(step_error, unwind_error, left=left, span_release_error=release_error) from step_error
    notes = [] if none_serves_new or not environments.made_builds else [NEW_BUILD_KEPT]
    if not_converged is not None:
        unconverged = InstallUnwindError(
            step_error, not_converged, left=_UNDO_NOT_CONVERGED, span_release_error=release_error
        )
        _add_notes(unconverged, notes)
        raise unconverged from step_error
    if environments.restores_builds:
        notes.insert(0, ENVIRONMENT_RESTORED)
    _add_notes(step_error, notes)
    return release_error


def _add_notes(error: BaseException, notes: list[str]) -> None:
    for note in notes:
        error.add_note(note)


async def _put_config_back(
    svc: ConfigService, cm: Any, undo: ProvidesUndo | None, written: env_apply.EnvWrite | None
) -> ApplyResult | None:
    """Reverse a provides patch and an env write in one write through the pipeline; its result, ``None`` if none ran.

    With no patch to reverse the env alone is written, and only where a store read finds something
    to revert, so an operation that persisted nothing broadcasts nothing. A key another write
    replaced since refuses the whole reversal with nothing written. The validation judges no prior
    value by the settings groups, except one of the settings it reads itself; the build judges the pair.
    """
    if undo is None:
        if written is None or not (written.values or written.added_marks):
            return None
        if not env_apply.revert_env_plan(written, stored_env(cm)):
            return None
        return await svc.apply_derived_env_change(
            lambda stored: env_apply.revert_env_plan(written, stored), judge_setting_values=False
        )

    def mutator(document: dict[str, Any]) -> None:
        revert_provides(document, undo)

    async def prepare(stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return env_apply.revert_env_plan(written, stored), mutator

    return await svc.apply_env_and_change(prepare, judge_setting_values=False)
