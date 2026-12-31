"""Reverse a failed install, update or uninstall in the order that keeps what is stored loadable.

The plugin environments' ``current`` returns first to the builds in use before the operation, the new
builds kept (:meth:`~tai42_skeleton.marketplace.environments.change.OperationChange.point_back`). The
manifest patch and the env write are reversed next, in ONE write through the pipeline, each
from what the write exclusion holds stored
(:func:`~tai42_skeleton.marketplace.manifest_patch.revert_provides`,
:func:`~tai42_skeleton.marketplace.env_apply.revert_env_plan`), so every edit another
config door landed meanwhile stands and one build judges the pair the server ran with, under the
builds it ran on; the broadcast rebuilds every other worker under the same ones. That write is the step
that can be refused: a refusal points ``current`` at the new builds again and leaves everything the
operation landed standing. Then the attribution row goes back, and only then are the new builds deleted, so no
worker serves from a deleted one. The skill folders the operation created go last, once no restored
manifest entry can name a folder that is not there. Any failed sub-step escalates to
:class:`InstallUnwindError`, naming what stands.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from tai42_skeleton.app.lifecycle.config_reload import stored_env
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.marketplace import env_apply
from tai42_skeleton.marketplace.environments.change import OperationChange
from tai42_skeleton.marketplace.errors import ENVIRONMENT_PARTIALLY_CHANGED, InstallUnwindError
from tai42_skeleton.marketplace.manifest_patch import ProvidesUndo, revert_provides
from tai42_skeleton.marketplace.skill_files import WrittenSkillFolders, remove_created_folders
from tai42_skeleton.operations._broadcast import FleetBroadcastError

ENVIRONMENT_RESTORED = "the previous plugin environment was restored"

# What stands where the unwind stopped, by the step that failed.
_CHANGE_STANDS = "what the operation wrote stands; run it again or uninstall the plugin"
_ROW_STANDS = "the config and the plugin environment are as before the operation; the install record is not"
_CREATED_STANDS = "the change was undone; the plugin build and the skill folders it created were not all deleted"
_UNDO_NOT_CONVERGED = "the change was undone; not every worker is known to have loaded the config put back"


async def unwind_operation(
    step_error: BaseException,
    *,
    change: OperationChange | None,
    restore_row: Callable[[], Awaitable[object]] | None,
    provides_undo: ProvidesUndo | None,
    env_written: env_apply.EnvWrite | None,
    written_folders: WrittenSkillFolders | None,
    svc: ConfigService,
    cm: Any,
) -> str | None:
    """Reverse an operation whose step after the environment swap failed or was cancelled.

    Makes the builds in use before ``change`` current again (``None`` when the operation changed no
    environment), reverses in one write the provides patch when it had persisted
    (``provides_undo`` is that patch's :class:`ProvidesUndo`, ``None`` when nothing persisted) and the
    operation's env write ``env_written`` (:func:`_put_config_back`), puts the attribution row back as
    it was through ``restore_row`` (``None`` when the operation wrote no row), deletes the builds
    ``change`` made, then the skill
    folders ``written_folders`` names as created (``None`` when the operation wrote none;
    :func:`~tai42_skeleton.marketplace.skill_files.remove_created_folders`). A refused config write
    stops the unwind there, ``change``'s builds current again and the operation's change standing whole; one
    that landed and whose propagation failed is undone to the end and then raised. A restored environment
    adds :data:`ENVIRONMENT_RESTORED` as a note on ``step_error``, which the caller re-raises.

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
        try:
            release_error = await _put_config_back(svc, cm, provides_undo, env_written)
        except FleetBroadcastError as landed:
            not_converged, release_error = landed, landed.span_release_error
        except Exception:
            environments.point_forward()
            left = _CHANGE_STANDS
            raise
        left = _ROW_STANDS
        if restore_row is not None:
            await restore_row()
        left = _CREATED_STANDS
        environments.delete_new()
        if written_folders is not None:
            await remove_created_folders(written_folders)
    except Exception as unwind_error:
        raise InstallUnwindError(step_error, unwind_error, left=left, span_release_error=release_error) from step_error
    if not_converged is not None:
        raise InstallUnwindError(
            step_error, not_converged, left=_UNDO_NOT_CONVERGED, span_release_error=release_error
        ) from step_error
    if environments.restores_builds:
        step_error.add_note(ENVIRONMENT_RESTORED)
    return release_error


async def _put_config_back(
    svc: ConfigService, cm: Any, undo: ProvidesUndo | None, written: env_apply.EnvWrite | None
) -> str | None:
    """Reverse a provides patch and an env write in one write through the pipeline; its failed span release.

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
        reverted = await svc.apply_derived_env_change(
            lambda stored: env_apply.revert_env_plan(written, stored), judge_setting_values=False
        )
        return reverted.span_release_error

    def mutator(document: dict[str, Any]) -> None:
        revert_provides(document, undo)

    async def prepare(stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return env_apply.revert_env_plan(written, stored), mutator

    return (await svc.apply_env_and_change(prepare, judge_setting_values=False)).span_release_error
