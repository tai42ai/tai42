"""The refusal of an MCP selection change that would stop picking a tool something still uses.

Every write of a server's selection passes :class:`~tai42_skeleton.config.service.ConfigService`: a
manifest write runs :func:`refuse_held_unpicks` on the stored document and the one it would persist, a
write of a mounted server's settings :func:`refuse_unpicks` on the two selections. The check judges the
write's candidate: the configuration it would persist and the env it would leave, with the stored
presets and the listing this worker bound the server from, not the bound set, which holds only the
selected tools.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import selection_admits
from tai42_skeleton.operations.holders import JudgedConfig, rename_holders_by_tool, used_by_refusal
from tai42_skeleton.operations.listing_failure import listing_failure
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.naming import is_served_under

if TYPE_CHECKING:
    from tai42_contract.manifest import TaiMCPConfig

    from tai42_skeleton.manifest import Manifest


@dataclass(frozen=True)
class SelectionChange:
    """One server's entry before and after a write; ``name`` is what a refusal calls the server.

    ``prefix`` is what its tools are served under.
    """

    name: str
    prefix: str
    before: TaiMCPConfig
    after: TaiMCPConfig


async def unpick_holders(names: Sequence[str], config: JudgedConfig) -> dict[str, list[ReferenceHolder]]:
    """Who still uses each tool in ``names`` in ``config``, keyed by tool; each summary names the tool it holds.

    For each tool: every preset in ``config`` whose ``base_tool`` is that tool, then everything
    :func:`rename_holders_by_tool` names for it and the extension branches this worker has bound
    off it in ``config``; a holder both legs name (one kind, name and place) is listed once, as the
    first leg names it. Every rename referee is asked once, for all of ``names`` together.
    """
    renamed = await rename_holders_by_tool({name: instance.app.tools.branches_of(name) for name in names}, config)
    by_tool: dict[str, list[ReferenceHolder]] = {}
    for name in names:
        holders = [
            holder_kinds.PRESET.holder(name=preset, summary=f"preset {preset!r} has base tool {name!r}")
            for preset, body in sorted(config.presets.bodies.items())
            if body.base_tool == name
        ]
        listed = {_place(holder) for holder in holders}
        for holder in renamed[name]:
            if _place(holder) not in listed:
                listed.add(_place(holder))
                holders.append(holder)
        by_tool[name] = holders
    return by_tool


def _place(holder: ReferenceHolder) -> tuple[str, str, str, tuple[tuple[str, str | int], ...]]:
    """Which reference ``holder`` is, whatever its summary says of it."""
    return holder.kind, holder.tag, holder.name, tuple(sorted(holder.locator.items()))


def _listed_names(change: SelectionChange) -> list[str]:
    """The names the lists of ``change``'s two entries carry that are served names of its server."""
    names = [name for entry in (change.before, change.after) for name in (*entry.include, *entry.exclude)]
    return [name for name in dict.fromkeys(names) if is_served_under(change.prefix, name)]


async def _served(entry: TaiMCPConfig, served_names: Callable[[TaiMCPConfig], Awaitable[Sequence[str]]]) -> set[str]:
    try:
        return set(await served_names(entry))
    except Exception as exc:
        raise listing_failure(
            f"tool selection of {entry.title!r} cannot be checked: the server did not list its tools", exc
        ) from exc


class _CandidateOnce:
    """The write's candidate configuration, built at the first ask and kept for the rest of one check.

    Its presets are the stored ones read then, its settings env the one the write leaves, its
    tool-extensions map the one the write leaves.
    """

    def __init__(self, env: Mapping[str, str], tool_extensions: Mapping[str, Sequence[Any]]) -> None:
        self._env = env
        self._tool_extensions = tool_extensions
        self._config: JudgedConfig | None = None

    async def get(self) -> JudgedConfig:
        if self._config is None:
            self._config = await JudgedConfig.build(await StoredPresets.read(), self._env, self._tool_extensions)
        return self._config


async def _blocked_unpicks(
    change: SelectionChange,
    served_names: Callable[[TaiMCPConfig], Awaitable[Sequence[str]]],
    candidate: _CandidateOnce,
) -> dict[str, list[ReferenceHolder]]:
    """The names ``change`` stops picking that something still uses, each with its holders."""
    old, new = change.before, change.after

    def leaves(name: str) -> bool:
        return selection_admits(name, old.include, old.exclude) and not selection_admits(name, new.include, new.exclude)

    leaving = {name for name in _listed_names(change) if leaves(name)}
    served: set[str] | None = None
    if not old.include and new.include:
        served = await _served(old, served_names)
        leaving |= {name for name in served if leaves(name)}

    held: dict[str, list[ReferenceHolder]] = {}
    if leaving:
        unpicked = await unpick_holders(sorted(leaving), await candidate.get())
        held = {name: holders for name, holders in unpicked.items() if holders}
    if not held:
        return {}
    if served is None:
        served = await _served(old, served_names)
    return {name: holders for name, holders in held.items() if name in served}


async def refuse_held_unpicks(
    before: Iterable[TaiMCPConfig],
    after: Manifest,
    served_names: Callable[[TaiMCPConfig], Awaitable[Sequence[str]]],
    env: Mapping[str, str],
) -> None:
    """:func:`refuse_unpicks` for each title both the stored ``mcp`` entries ``before`` and ``after`` hold."""
    stored = {entry.title: entry for entry in before}
    changes = [
        SelectionChange(name=entry.title, prefix=entry.title, before=stored[entry.title], after=entry)
        for entry in after.mcp
        if entry.title in stored
    ]
    await refuse_unpicks(changes, after.tool_extensions, served_names, env)


async def refuse_unpicks(
    changes: Iterable[SelectionChange],
    tool_extensions: Mapping[str, Sequence[Any]],
    served_names: Callable[[TaiMCPConfig], Awaitable[Sequence[str]]],
    env: Mapping[str, str],
) -> None:
    """Raise ``ConflictError`` when one of ``changes`` would stop picking a tool something still uses.

    For each whose ``include`` or ``exclude`` differs, the leaving names are the listed names (those
    carrying the server's served-name prefix) that ``selection_admits`` turns from picked before to not
    picked after, plus, when it picked by exclusion and then picks by an include list, the served names
    it turns so (``served_names`` lists the entry before for that). The holders are judged in the
    write's candidate: the stored presets' active bodies, read once, at the first leaving name, each
    walked at most once for the whole check; the settings ``env`` gives, walked at most once; and
    ``tool_extensions``. The leaving names are put to :func:`unpick_holders` together. When a leaving
    name has a holder, the server is listed (once per change): a held name it does not serve is
    not bound through this entry and does not refuse, and any other refuses.
    A listing failure raises naming the title (:func:`listing_failure`): a 503 with ``code``
    ``mcp-server-starting`` while the server's start is in progress, a 503 with ``code``
    ``mcp-server-not-loaded`` when this worker has not loaded the server, else a 502 with the
    recorded cause. The check never passes on a server it could not list.
    """
    candidate = _CandidateOnce(env, tool_extensions)
    used: list[tuple[str, list[ReferenceHolder]]] = []
    for change in changes:
        old, new = change.before, change.after
        if (list(old.include), list(old.exclude)) == (list(new.include), list(new.exclude)):
            continue
        blocked = await _blocked_unpicks(change, served_names, candidate)
        used.extend((f"{change.name}: {name}", holders) for name, holders in blocked.items())
    if used:
        raise await used_by_refusal(used)
