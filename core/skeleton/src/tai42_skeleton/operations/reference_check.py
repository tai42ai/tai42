"""The one check that every name a write stores resolves in the reach of the person who writes.

Every write door hands its references here; a miss is one 400 naming every unresolved
reference, one line each, in the order the door gave them. A ``template`` reference is a
stored template id, resolved by the storage provider; an ``agent`` reference is an agent
template's name, resolved by the template store.

A tool or an agent is read with the acting principal's own right, whatever records are in flight,
and one out of that reach is refused as one that does not exist. Where no principal acts, every
one there is resolves.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, assert_never

from tai42_contract.access_control import acting_principal
from tai42_contract.tools import TemplateRef

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.template_reach import templates_in_reach
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.storage.references import template_fault_lines
from tai42_skeleton.tools.dispatch_gate import own_view


@dataclass(frozen=True)
class RegistryReference:
    """A name a write stores, the registry that must serve it, and where the holder names it.

    ``kind`` is the caller-facing label ("base tool", "hook tool", "stored id"); ``site`` is
    the place inside the holder, set for references met at or under an extractor entry and
    for every ``template`` reference.
    """

    kind: str
    name: str
    registry: Literal["tool", "agent", "template", "channel"] = "tool"
    site: str | None = None


def _refusal_line(ref: RegistryReference) -> str:
    at = f" at {ref.site}" if ref.site is not None else ""
    return f"{ref.kind} {ref.name!r}{at} is not a registered {ref.registry}"


def reference_refusal(missing: Sequence[RegistryReference]) -> str:
    """One line per missing reference: ``<kind> '<name>'[ at <site>] is not a registered <registry>``."""
    return "\n".join(_refusal_line(ref) for ref in missing)


async def tools_a_write_may_name(names: Iterable[str]) -> set[str]:
    """The tools among ``names`` a write may store: bound, and in the acting principal's own view where one acts.

    Each distinct name is looked up once. A tool only an administrator may run is among them.
    """
    distinct = list(dict.fromkeys(names))
    bound = await asyncio.gather(*(instance.app.tools.has_tool(name) for name in distinct))
    served = {name for name, is_bound in zip(distinct, bound, strict=True) if is_bound}
    return served if acting_principal() is None else await own_view(instance.app, served)


async def _agents_a_write_may_name(names: Iterable[str]) -> set[str]:
    """The agent templates among ``names`` a write may store: stored, and read by the acting principal where one acts.

    A disabled one its owner names is among them; its use is what is refused.
    """
    ownership = await agent_template_store().ownership_named(set(names))
    return {name for name, _ in ownership} if acting_principal() is None else await templates_in_reach(ownership)


async def _names_a_write_may_store(registry: Literal["tool", "agent", "channel"], names: Iterable[str]) -> set[str]:
    match registry:
        case "tool":
            return await tools_a_write_may_name(names)
        case "agent":
            return await _agents_a_write_may_name(names)
        case "channel":
            return set(instance.app.channels.names())
        case _:
            assert_never(registry)


async def _unresolved_names(refs: list[RegistryReference]) -> set[RegistryReference]:
    """The tool, agent and channel refs a write may not store; each registry is read once, and only where named."""
    missing: set[RegistryReference] = set()
    registries: tuple[Literal["tool", "agent", "channel"], ...] = ("tool", "agent", "channel")
    for registry in registries:
        named = [ref for ref in refs if ref.registry == registry]
        if named:
            storable = await _names_a_write_may_store(registry, (ref.name for ref in named))
            missing.update(ref for ref in named if ref.name not in storable)
    return missing


def as_template_ref(ref: RegistryReference) -> TemplateRef:
    """A ``template`` reference as the contract's ``TemplateRef``; a site-less one is a programming error."""
    if ref.site is None:
        raise RuntimeError(f"stored id {ref.name!r} reference carries no site")
    return TemplateRef(id=ref.name, site=ref.site)


async def reference_fault_lines(refs: Iterable[RegistryReference]) -> list[str]:
    """One refusal line per unresolved ref, in input order, de-duplicated."""
    unique = list(dict.fromkeys(refs))
    missing = await _unresolved_names(unique)
    template_lines = await template_fault_lines(as_template_ref(ref) for ref in unique if ref.registry == "template")
    lines: list[str] = []
    for ref in unique:
        if ref.registry == "template":
            line = template_lines.get(as_template_ref(ref))
            if line is not None:
                lines.append(line)
        elif ref in missing:
            lines.append(_refusal_line(ref))
    return lines


async def assert_references_resolve(refs: Iterable[RegistryReference]) -> None:
    """Raise ``BadRequestError`` with every fault line, joined by newlines, when any ref does not resolve."""
    lines = await reference_fault_lines(refs)
    if lines:
        raise BadRequestError("\n".join(lines))


__all__ = [
    "RegistryReference",
    "as_template_ref",
    "assert_references_resolve",
    "reference_fault_lines",
    "reference_refusal",
    "tools_a_write_may_name",
]
