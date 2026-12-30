"""The announcement of a preset's changed active version to the activation cascades of its base tool."""

from __future__ import annotations

import logging

from tai42_contract.errors import CompletionOwedError
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.app import instance
from tai42_skeleton.presets.definition import _PRESET_KIND
from tai42_skeleton.versioning.restore_checks import AfterRestoreOutcome, RestoredLive, register_after_restore

logger = logging.getLogger(__name__)


class ActivationNotAnnouncedError(CompletionOwedError):
    """A preset's activation that landed whose announcement stopped at a raising cascade.

    The preset's next activation runs every cascade of its base tool again.
    """

    def __init__(self, name: str, version: int, cause: BaseException) -> None:
        """Report preset ``name`` active at ``version``, its cascades stopped by ``cause``."""
        super().__init__(
            f"preset {name!r} stands at version {version}",
            f"its activation cascades, which a rollback to version {version} or a new saved version runs again, "
            f"did not all run through",
            cause,
        )


async def announce_activation(name: str, base_tool: str, version: int) -> list[str]:
    """Call every activation cascade of ``base_tool`` for preset ``name``; the lines they returned, in order.

    Every door that changes an existing preset's active version calls it once the version is in the
    store and, where the door binds it, bound on this worker and fanned out, and carries what it
    returns as its answer's ``notes``; a door that does not is wrong. ``version`` is the one the door
    activated. A cascade raising, whatever it raised, is the activation's owed completion
    (:class:`ActivationNotAnnouncedError`): the version stands, no later cascade is called and no
    line is carried.
    """
    notes: list[str] = []
    for cascade in instance.app.presets.activation_cascades(base_tool):
        try:
            notes.extend(await cascade(name))
        except Exception as exc:
            logger.exception("an activation cascade of preset %r failed at version %s", name, version)
            raise ActivationNotAnnouncedError(name, version, exc) from exc
    return notes


async def _announce_restored_presets(restored: RestoredLive) -> AfterRestoreOutcome:
    """Announce each live preset whose active text a restore changed; every line names its preset and version.

    A preset whose cascade raises is one of the errors, and the next one is announced all the same.
    """
    notes: list[str] = []
    errors: list[str] = []
    for name in restored.changed:
        active = await instance.app.presets.get_active_versioned_body(name)
        try:
            lines = await announce_activation(name, active.body.base_tool, active.version)
        except ActivationNotAnnouncedError as exc:
            errors.append(error_text(exc))
            continue
        notes.extend(f"preset {name!r} (version {active.version}): {line}" for line in lines)
    return AfterRestoreOutcome(notes=notes, errors=errors)


register_after_restore(_PRESET_KIND, _announce_restored_presets)
