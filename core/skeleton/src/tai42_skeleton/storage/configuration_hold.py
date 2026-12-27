"""The hold a deployment-wide configuration keeps on a stored file shared with everyone that it reads.

While a setting, a role or a principal's policy names a stored file shared with ``*``, or a text
that includes it at any depth, the file is held as it is: its edit, and a write of its record that
would leave it not shared with ``*``, are refused with those configurations. A file not shared with
``*`` is held by nothing here, whatever reads it. Each refusal is read while the file's record is
held, against the configurations the deployment holds then — a setting as the stored env converges
every worker to it, never one process's env. A configuration's write holds the records of the files
it names through its commit, so a refusal waits for that write and reads what it landed.
"""

from __future__ import annotations

from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app.template_delete_referees import CONFIGURATION_REFEREES
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.tools import holder_kinds

_CONFIGURATION_KINDS: Final = frozenset(
    {holder_kinds.SETTING.kind, holder_kinds.ROLE.kind, holder_kinds.PRINCIPAL.kind}
)

_TAIL: Final = "change those configurations first"


async def _configuration_holders(resource_id: str) -> list[ReferenceHolder]:
    """Every deployment-wide configuration reading ``resource_id``: its setting, role and principal holders, in order.

    One reads it by naming it, or by naming a text that includes it at any depth by a literal name.
    """
    named: list[tuple[str, ReferenceHolder]] = []
    for referee in CONFIGURATION_REFEREES:
        for named_id, holders in (await referee()).items():
            named.extend((named_id, holder) for holder in holders if holder.kind in _CONFIGURATION_KINDS)
    reading = frozenset({resource_id})
    others = frozenset(named_id for named_id, _holder in named) - reading
    if others:
        including = await tai42_app.storage.resource_manager.roots_reaching_each(others, reading, unread=reading)
        reading |= including[resource_id]
    return [holder for named_id, holder in named if named_id in reading]


async def _refuse_held(resource_id: str, head: str) -> None:
    # The renderer's module reads the stored files' references, which import this module.
    from tai42_skeleton.operations.holders import holders_refusal

    holders = await _configuration_holders(resource_id)
    if holders:
        raise await holders_refusal(head, holders, _TAIL)


async def refuse_held_edit(resource_id: str, record: StoredFileOwnership) -> None:
    """Refuse the edit of ``resource_id``, its record as held, with a ``409`` while a configuration holds it."""
    if record.shared_with_everyone:
        await _refuse_held(resource_id, f"file {resource_id} cannot be edited")


async def refuse_held_lowering(resource_id: str, record: StoredFileOwnership, updated: StoredFileOwnership) -> None:
    """Refuse replacing ``resource_id``'s held ``record`` with ``updated`` where that leaves it not shared with ``*``.

    A ``409`` while a configuration holds the file, its head by what ``updated`` leaves: the file
    private (``cannot be unshared``) or shared with named principals.
    """
    if record.shared_with_everyone and not updated.shared_with_everyone:
        left = "unshared" if updated.shared_with is None else "shared with named principals"
        await _refuse_held(resource_id, f"file {resource_id} cannot be {left}")


__all__ = ["refuse_held_edit", "refuse_held_lowering"]
