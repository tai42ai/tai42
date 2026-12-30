"""The titles of a manifest's ``mcp`` entries as names of the one list of tools' and connectors' names.

A title stands in the list as it is served. A write is refused where a served title of its document
breaks the rule of a chosen name or stands there twice; the titles it adds are asked of the list,
those it keeps are its own.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable
from typing import TYPE_CHECKING, Any

from tai42_contract.chosen_name import chosen_name_refusal

from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.tools.naming import as_served, name_taken_refusal

if TYPE_CHECKING:
    from tai42_contract.manifest import TaiMCPConfig


def refuse_unsound_titles(entries: Iterable[TaiMCPConfig]) -> None:
    """Refuse ``entries`` whose served titles do not each name one entry.

    Raises ``ValueError`` for one that breaks the rule of a chosen name only as it is served, and the
    ``409`` of a taken name for the second of two entries served under one title.
    """
    held: dict[str, str] = {}
    for entry in entries:
        served = as_served(entry.title)
        refusal = chosen_name_refusal("manifest entry", served)
        if refusal is not None:
            raise ValueError(f"manifest entry {entry.title} is served as {served}: {refusal}")
        if served in held:
            raise ConflictError(name_taken_refusal(served, f"the manifest entry {held[served]}"))
        held[served] = entry.title


def served_titles(section: Any) -> set[str]:
    """The titles, as served, of an ``mcp`` section that is not validated: one broken by hand keeps those it holds."""
    entries = section if isinstance(section, list) else []
    titles = (entry.get("title") for entry in entries if isinstance(entry, dict))
    return {as_served(title) for title in titles if isinstance(title, str)}


async def refuse_taken_titles(
    kept: Collection[str], entries: Iterable[TaiMCPConfig], name_holder: Callable[[str], Awaitable[str | None]]
) -> None:
    """Raise the ``409`` of a title ``entries`` add to the ``kept`` ones (:func:`served_titles`) that is taken.

    The entry of an installed connector's own server is titled by that connector's name, so the
    connector does not hold it against its own entry.
    """
    for entry in entries:
        served = as_served(entry.title)
        if served in kept:
            continue
        holder = await name_holder(served)
        managed = entry.managed
        own = None if managed is None or managed.sub_service is None else f"connector {managed.connector_id}"
        if holder is not None and holder != own:
            raise ConflictError(name_taken_refusal(served, holder))
