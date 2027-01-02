"""The agent template as a kind of place: its records with their conversion lines, and the write of the lines alone."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.sessions import AGENT_TEMPLATE_KIND
from tai42_contract.versioning.errors import DocumentActiveVersionMovedError, DocumentNotFoundError

from tai42_skeleton.media_formats.places import ConversionPlaceKind, ConversionPlaceRecord
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.template_ownership import template_owner_write
from tai42_skeleton.operations.sessions.template_reads import list_agents, listed_templates
from tai42_skeleton.operations.sessions.template_writes import save_agent_version
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.sessions.template_store import agent_template_store


async def _list_in_reach() -> list[ConversionPlaceRecord]:
    """The templates in the caller's reach with their active versions' lines; none with no skeleton database."""
    return [
        ConversionPlaceRecord(name=each.name, ownership=each.ownership, conversions=each.body.conversions, target=None)
        for each in await listed_templates()
    ]


async def _write_lines(name: str, lines: Sequence[ConversionLine]) -> ConversionPlaceRecord:
    """Add a version of template ``name`` that differs from the active one in its lines alone.

    The stored folders keep the files the active version pins. A version another write made active since the
    read is refused with a 409, nothing written.
    """
    require_versioned_store()
    store = agent_template_store()
    async with template_owner_write(name, OwnershipAct.NEW_VERSION) as ownership:
        try:
            active = await store.active_version(name)
            body = active.body.model_copy(update={"conversions": list(lines)})
            await store.save_version(name, body, checked=active)
        except DocumentNotFoundError as exc:
            raise RecordOutOfReachError(AGENT_TEMPLATE_KIND, name) from exc
        except DocumentActiveVersionMovedError as exc:
            raise ConflictError(f"version {exc.version} of agent {name} is no longer the active one") from exc
    return ConversionPlaceRecord(name=name, ownership=ownership, conversions=body.conversions, target=None)


def agent_template_place_kind() -> ConversionPlaceKind:
    """The agent template's kind of place."""
    return ConversionPlaceKind(
        kind=AGENT_TEMPLATE_KIND,
        list_operation=list_agents,
        save_operation=save_agent_version,
        save_name_argument="name",
        list_in_reach=_list_in_reach,
        write_lines=_write_lines,
    )


__all__ = ["agent_template_place_kind"]
