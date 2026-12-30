"""The move of a stored preset off a name a module's seed takes, to the record's displaced key."""

from __future__ import annotations

from tai42_contract.presets import PRESET_KIND
from tai42_contract.presets.errors import PresetExistsError, PresetNotFoundError

from tai42_skeleton.app import instance
from tai42_skeleton.operations.presets.rename import move_in_open_ends, run_rename_cascades
from tai42_skeleton.ownership.owner_write import record_held
from tai42_skeleton.presets.quarantine import displaced_key


async def displace_record(name: str) -> None:
    """Move the preset stored under ``name``, whoever owns it, to its least free displaced key.

    A rename no principal makes: the record moved under its write lock with its name in each open end
    of its owner, every rename cascade run for its name, its own overlay row re-keyed last. ``name``
    is bound by nothing, so no holder is asked and the record has no branch. A cascade raising moves
    the record back and raises.
    """
    key = await _move_to_displaced_key(name)
    if key is None:
        return
    await run_rename_cascades(name, key, [(name, key)])
    await instance.app.tool_meta.store.rename_tool(name, key)


async def _move_to_displaced_key(name: str) -> str | None:
    """Re-key the record to the first ``<name>~<n>`` no record holds; ``None`` where its owner took it off ``name``."""
    n = 1
    async with record_held(PRESET_KIND, name) as share:
        while True:
            key = displaced_key(name, n)
            try:
                async with instance.app.versioning.store.transaction() as tx:
                    record = await instance.app.presets.store.rename_preset(name, key, tx=tx)
                    await move_in_open_ends(share, tx, record, name)
            except PresetNotFoundError:
                return None
            except PresetExistsError:
                n += 1
            else:
                return key
