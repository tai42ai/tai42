"""Which stored texts a text reaches through ``{% include %}``/``{% extends %}``/``{% import %}``, at any depth.

A text reaches each template it names by a literal name, and every template those reach. Every
walk goes forward from the texts a caller holds, reading each text's references through
``references_of``, which answers ``None`` for an id that holds no template: one not stored, not
UTF-8 text, or not parsing. Such an id is reached but reaches nothing further, as a render that
reaches it stops there. Each level's reads are in flight together; a read that fails propagates
as :func:`~tai42_skeleton.template.concurrent_faults.faults_as_themselves` raises it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from typing import Any

from tai42_skeleton.template.concurrent_faults import faults_as_themselves
from tai42_skeleton.template.render_cache import TemplateReferences

#: The references of the template stored at a store key, or ``None`` when the key holds no template.
ReferencesOf = Callable[[str], Coroutine[Any, Any, TemplateReferences | None]]


async def _references_of_each(ids: Iterable[str], references_of: ReferencesOf) -> dict[str, TemplateReferences | None]:
    ordered = sorted(ids)
    if len(ordered) == 1:
        return {ordered[0]: await references_of(ordered[0])}
    with faults_as_themselves():
        async with asyncio.TaskGroup() as group:
            tasks = {template_id: group.create_task(references_of(template_id)) for template_id in ordered}
    return {template_id: task.result() for template_id, task in tasks.items()}


async def reaches(roots: frozenset[str], target: str, references_of: ReferencesOf) -> bool | None:
    """Whether ``roots`` reach ``target``, ``roots`` included; ``None`` when it turns on a name given by an expression.

    A name given by an expression is known only at render, so whether a text naming one reaches
    ``target`` is not known here. ``target`` is reached the moment a level holds it, before its
    own references are read.
    """
    reached: set[str] = set()
    level = set(roots)
    while level:
        if target in level:
            return True
        reached |= level
        following: set[str] = set()
        for references in (await _references_of_each(level, references_of)).values():
            if references is None:
                continue
            if references.computed:
                return None
            following |= references.literal
        level = following - reached
    return False


async def _literal_names_read(
    roots: frozenset[str], unread: frozenset[str], references_of: ReferencesOf
) -> dict[str, frozenset[str]]:
    """The literal names of each text ``roots`` reach by literal names at any depth, ``roots`` included, by id.

    Each text is read once; no id of ``unread`` is read, so the walk does not go on through one. A text that holds
    no template names nothing.
    """
    names: dict[str, frozenset[str]] = {}
    level = set(roots - unread)
    read: set[str] = set()
    while level:
        read |= level
        following: set[str] = set()
        for template_id, references in (await _references_of_each(level, references_of)).items():
            if references is None:
                continue
            names[template_id] = references.literal
            following |= references.literal
        level = following - read - unread
    return names


async def reached_from(roots: frozenset[str], references_of: ReferencesOf) -> frozenset[str]:
    """Every id ``roots`` name by literal names at any depth; a root only where a text reached names it."""
    return frozenset().union(*(await _literal_names_read(roots, frozenset(), references_of)).values())


async def roots_reaching_each(
    roots: frozenset[str], targets: frozenset[str], unread: frozenset[str], references_of: ReferencesOf
) -> dict[str, frozenset[str]]:
    """The ids of ``roots`` that reach each of ``targets`` by literal names through the texts read, keyed by target.

    Reads each text reachable from ``roots`` once, targets included, except the ids of ``unread``,
    then follows the names read back from each target: a target is a text like any other, so a root
    reaches what a target it reaches includes unless that target is unread, and a root that is a
    target reaches itself only where a text names it. A
    template a text names by an expression is known only at render and links nothing here, where
    :func:`reaches` answers ``None`` for it instead: a delete has no arguments to render with.
    Every target is a key, mapped to nothing where no root reaches it.
    """
    included_by: dict[str, set[str]] = {}
    for template_id, names in (await _literal_names_read(roots, unread, references_of)).items():
        for name in names:
            included_by.setdefault(name, set()).add(template_id)
    reaching_each: dict[str, frozenset[str]] = {}
    for target in targets:
        reaching: set[str] = set()
        level = {target}
        while level:
            level = {text for name in level for text in included_by.get(name, ())} - reaching
            reaching |= level
        reaching_each[target] = frozenset(reaching & roots)
    return reaching_each


__all__ = ["ReferencesOf", "reached_from", "reaches", "roots_reaching_each"]
