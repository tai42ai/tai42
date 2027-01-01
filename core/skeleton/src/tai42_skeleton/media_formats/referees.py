"""The media conversions that hold a tool's name, told to the principal who acts.

A conversion of the acting principal's own list and one for everyone is told by its pair; the own ones
of other people are a count. A disabled principal's own conversions hold nothing, and the own one of the
owner of the preset or the connector behind the tool is told to that owner alone: it goes with their record.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from tai42_contract.media_formats import MediaConversionRecord
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.access_control import management
from tai42_skeleton.media_formats.formats import pair_label
from tai42_skeleton.media_formats.store import conversions_naming
from tai42_skeleton.ownership.standing import acting_owner, owners_have_standing
from tai42_skeleton.tools import holder_kinds


def _own_holder(conversion: MediaConversionRecord) -> ReferenceHolder:
    pair = pair_label(conversion.from_format, conversion.to_format)
    return holder_kinds.MEDIA_CONVERSION.holder(
        name=pair,
        locator={"list": "own", "tool": conversion.tool},
        summary=f"your conversion {pair} uses {conversion.tool!r}",
    )


def _everyones_holder(conversion: MediaConversionRecord) -> ReferenceHolder:
    pair = pair_label(conversion.from_format, conversion.to_format)
    return holder_kinds.MEDIA_CONVERSION.holder(
        name=pair,
        locator={"list": "everyone", "tool": conversion.tool},
        summary=f"conversion {pair} for everyone uses {conversion.tool!r}; an administrator can remove it",
    )


def _others_holder(tool: str, count: int) -> ReferenceHolder:
    held, them = ("conversion of others uses", "it") if count == 1 else ("conversions of others use", "them")
    return holder_kinds.MEDIA_CONVERSION.holder(
        name=tool, locator={"count": count}, summary=f"{count} {held} {tool!r}; only they can remove {them}"
    )


async def _enabled_principals() -> set[str]:
    """Every principal whose account is enabled; with access control off there is none beside the acting one."""
    if not owners_have_standing():
        return set()
    return {row["user_id"] for row in await management.list_principals() if not row["disabled"]}


async def _count_of_others(conversions: Sequence[MediaConversionRecord]) -> Counter[str]:
    """How many of ``conversions``, other people's own, hold each tool."""
    from tai42_skeleton.operations.owned_tools import records_behind

    if not conversions:
        return Counter()
    enabled = await _enabled_principals()
    standing = [conversion for conversion in conversions if conversion.owner in enabled]
    behind = await records_behind({conversion.tool for conversion in standing})
    record_owners = {tool: record.owner for tool, record in behind.items() if record is not None}
    return Counter(conversion.tool for conversion in standing if conversion.owner != record_owners.get(conversion.tool))


async def media_conversion_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """The conversions that name one of ``names``: the caller's own, those for everyone, then a count of others'."""
    conversions = await conversions_naming(names)
    caller = acting_owner()
    everyones = [each for each in conversions if each.owner is None]
    own = [each for each in conversions if each.owner is not None and each.owner == caller]
    others = await _count_of_others([each for each in conversions if each.owner not in (None, caller)])
    holders: dict[str, list[ReferenceHolder]] = {}
    for conversion in own:
        holders.setdefault(conversion.tool, []).append(_own_holder(conversion))
    for conversion in everyones:
        holders.setdefault(conversion.tool, []).append(_everyones_holder(conversion))
    for tool, count in others.items():
        holders.setdefault(tool, []).append(_others_holder(tool, count))
    return holders


__all__ = ["media_conversion_referee"]
