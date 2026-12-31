"""Reverse a failed install, update or uninstall in the order that keeps the fleet consistent.

The plugin environments go back first: each ``current`` returns to the build that was in
use before the operation and the new build is deleted, with no pip call
(:meth:`~tai42_skeleton.marketplace.environments.change.OperationChange.swap_back`), so the
config's build imports against the environment the restored manifest was
written for. The attribution row goes back next, so that build mounts the plugin's routes
where the restored row says. The manifest patch and the env write are then reversed in ONE write
through the pipeline, each from what the write exclusion holds stored
(:func:`~tai42_skeleton.marketplace.manifest_patch.revert_provides`,
:func:`~tai42_skeleton.marketplace.env_apply.revert_env_plan`), so every edit another
config door landed meanwhile stands and one build judges the pair the server ran with. The
skill folders the operation created go last, once no restored manifest entry can name a folder
that is not there. Any failed sub-step escalates to :class:`InstallUnwindError`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from tai42_skeleton.app.lifecycle.config_reload import stored_env
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.marketplace import env_apply
from tai42_skeleton.marketplace.environments.change import OperationChange
from tai42_skeleton.marketplace.errors import InstallUnwindError
from tai42_skeleton.marketplace.manifest_patch import ProvidesUndo, revert_provides
from tai42_skeleton.marketplace.skill_files import WrittenSkillFolders, remove_created_folders
from tai42_skeleton.operations._broadcast import FleetBroadcastError

ENVIRONMENT_RESTORED = "the previous plugin environment was restored"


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

    Swaps the environments ``change`` made back (``None`` when the operation changed no
    environment), puts the attribution row back as it was through ``restore_row`` (``None`` when
    the operation wrote no row), reverses in one write the provides patch when it had persisted
    (``provides_undo`` is that patch's :class:`ProvidesUndo`, ``None`` when nothing persisted) and the
    operation's env write ``env_written`` (:func:`_put_config_back`), then deletes the skill
    folders ``written_folders`` names as created (``None`` when the operation wrote none;
    :func:`~tai42_skeleton.marketplace.skill_files.remove_created_folders`). A restored environment
    adds :data:`ENVIRONMENT_RESTORED` as a note on ``step_error``, which the caller re-raises.

    Returns the failed span release of the unwind's config write, ``None`` when it released or
    nothing was written. An escalated :class:`InstallUnwindError` carries the same where the write
    landed before the failure, a :class:`FleetBroadcastError` of the write itself (landed, then its
    propagation failed) included.
    """
    release_error: str | None = None
    try:
        if change is not None:
            change.swap_back()
        if restore_row is not None:
            await restore_row()
        release_error = await _put_config_back(svc, cm, provides_undo, env_written)
        if written_folders is not None:
            await remove_created_folders(written_folders)
    except Exception as unwind_error:
        if isinstance(unwind_error, FleetBroadcastError):
            release_error = unwind_error.span_release_error
        raise InstallUnwindError(step_error, unwind_error, span_release_error=release_error) from step_error
    if change is not None and change.restores_builds:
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
