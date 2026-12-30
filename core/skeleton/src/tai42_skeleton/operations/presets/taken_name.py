"""The one list of tools' and connectors' names, and the refusal of a chosen name it holds.

The list holds the tools' names (every bound tool's, every stored preset's and its extension
branches', bound or not) and the connectors' names, the prefixes tools are served under (a
connector's, each ``<name>_<sub_service>`` of a connector with several, and the title of each ``mcp``
entry as it is served); a custom connector's is read from its record, so one made at another worker is
found before this worker mounts it. A name is free or taken; its holder, this worker's binding before the store,
the store before the connectors, is one of ``connector <name>``, ``preset <name>``,
``the manifest entry <title>`` or ``the platform``. A create or a rename asks it of every name the body
binds, the preset's own and its branches'; a new version or a rollback of the branch names its body adds to
the version it replaces alone, and never of this worker's binding for the preset itself, which its rebind
replaces.

A custom connector's create or rename asks it of the one name typed.

And the claim of names at a write door: the lock over every name the write binds the preset under,
the list asked again under it.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager

from tai42_contract.manifest import ExtensionElement
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetExistsError, PresetNameConflictError
from tai42_contract.tools import ToolAlreadyRegisteredError

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.custom.store import held_connector_names
from tai42_skeleton.connectors.providers.registry import everyones_connectors
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.lock_keys import PRESET_LOCK_NAMESPACE
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.presets.manager import stored_tool_names
from tai42_skeleton.tools.binding.branch import added_branch_names, branch_names
from tai42_skeleton.tools.naming import connector_names, name_taken_refusal, prefix_of

# This submodule's own package generation; ``advisory_names_lock`` is read through it at call time, so a
# test's ``monkeypatch.setattr`` on the package attribute is honored.
_pkg = sys.modules["tai42_skeleton.operations.presets"]

#: The refusals a store write or a bind answers for a name taken since it was found free.
LOST_NAME_ERRORS = (PresetExistsError, PresetNameConflictError, ToolAlreadyRegisteredError)


def _tool_holder(name: str, presets: Mapping[str, str], *, own: str | None = None) -> str | None:
    """Who holds ``name`` as a tool: this worker's binding, but the preset ``own``'s, else a stored preset's.

    ``presets`` is the preset of each name the stored ones make. What this worker binds for ``own`` is
    replaced by ``own``'s write, whatever version it came from, so it holds nothing against that write;
    a stored preset under the name holds it still.
    """
    bound = instance.app._tool_binding.name_holder(name)
    if bound is not None and bound != (None if own is None else f"preset {own}"):
        return bound
    stored = presets.get(name)
    return None if stored is None else f"preset {stored}"


async def _stored_names() -> dict[str, str]:
    return stored_tool_names(await instance.app.presets.list_active_bodies())


async def _live_connector_names(asked: Collection[str]) -> dict[str, str]:
    """The holder of each connector's name: every installed one's and entry's, the custom ones' among ``asked``."""
    custom = {name: f"connector {name}" for name in await held_connector_names(asked)}
    return custom | connector_names(everyones_connectors().values(), instance.app._require_manifest().mcp)


async def tool_name_holder(name: str) -> str | None:
    """Who holds ``name`` among the tools' names, or ``None`` when no tool, stored preset or branch does."""
    return _tool_holder(name, await _stored_names())


async def standing_holder(name: str) -> str | None:
    """The holder the tool name ``name`` stands under, or ``None`` when nothing stands under it.

    It holds the name itself as a tool's or, of a served name, the prefix before its first ``__`` as a
    connector's.
    """
    holder, prefix = await tool_name_holder(name), prefix_of(name)
    if holder is not None or prefix is None:
        return holder
    return (await _live_connector_names([prefix])).get(prefix)


async def name_holders(names: Collection[str], *, own: str | None = None) -> dict[str, str]:
    """The holder of each of ``names`` the list holds, in their order; a free name is absent.

    What this worker binds for the preset ``own`` holds nothing.
    """
    if not names:
        return {}
    presets = await _stored_names()
    connectors = await _live_connector_names(names)
    holders = {name: _tool_holder(name, presets, own=own) or connectors.get(name) for name in names}
    return {name: holder for name, holder in holders.items() if holder is not None}


async def refuse_taken_name(
    name: str, extensions: Sequence[Sequence[ExtensionElement]] = (), *, replaces: PresetBody | None = None
) -> None:
    """Raise the ``409`` of a preset's or a custom connector's name, or of a branch's, that is taken.

    The name is ``name``, a branch's one ``extensions`` make under it.

    A create or a rename asks ``name`` and every branch of every holder. ``replaces`` is the active body of
    ``name`` a new version or a rollback replaces: the write asks the branch names its body adds to those
    ``replaces`` composes, and nothing of the names the record holds, ``name`` and ``replaces``'s branches;
    of an added name every holder refuses but this worker's binding for ``name`` itself. The name's law is
    the caller's check, made before this one.
    """
    if replaces is None:
        asked, own = [name, *sorted(branch_names(name, extensions))], None
    else:
        asked, own = sorted(added_branch_names(name, extensions, replaces.extensions)), name
    taken = await name_holders(asked, own=own)
    if taken:
        raise ConflictError(name_taken_refusal(*next(iter(taken.items()))))


@asynccontextmanager
async def claimed_names(
    held: Collection[str],
    name: str,
    extensions: Sequence[Sequence[ExtensionElement]] = (),
    *,
    replaces: PresetBody | None = None,
) -> AsyncIterator[None]:
    """Hold the fleet-wide lock over ``held`` for the body, the names :func:`refuse_taken_name` asks refused under it.

    The lock is taken in one statement; the list is asked again once it is held, so a holder found
    now took a name since the door's check, and a write elsewhere that binds one of ``held`` waits
    for the body and then reads what it stored.
    """
    async with _pkg.advisory_names_lock(SKELETON_COMPONENT, PRESET_LOCK_NAMESPACE, held):
        await refuse_taken_name(name, extensions, replaces=replaces)
        yield


def lost_name_refusal(
    exc: PresetExistsError | PresetNameConflictError | ToolAlreadyRegisteredError,
) -> ConflictError:
    """The ``409`` of a preset's name, or a branch's, another write or bind took after it was found free."""
    if isinstance(exc, PresetExistsError):
        holder = f"preset {exc.name}"
    else:
        holder = instance.app._tool_binding.name_holder(exc.name) or "another tool"
    return ConflictError(name_taken_refusal(exc.name, holder))


def refuse_bound_name(name: str) -> None:
    """Raise the ``409`` of a name a bound tool holds, the one check of a name no person typed."""
    holder = instance.app._tool_binding.name_holder(name)
    if holder is not None:
        raise ConflictError(name_taken_refusal(name, holder))
