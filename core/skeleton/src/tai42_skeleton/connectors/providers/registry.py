"""Connector registry — the one list of the deployment's connectors every reader asks.

One entry per connector holds what its declaration and its source say. The skeleton ships no
concrete connector. Each ``connectors`` entry in the manifest (an
:class:`~tai42_contract.connectors.InstalledConnector`, written by the item's install) is registered
through ``tai42_app.connectors.register_connector(entry)`` during boot/reload, which forwards to
:func:`register_connector` here; one refused fails the build. The custom connectors are held as their
records are read (:func:`hold_custom_connectors`).

An installed item's connector is everyone's. A custom one is reached as its record's ownership says,
read from the store at each question, so a share or a disable needs no new entry.

This module owns the registry STATE (the code-built generations), the registration and lookup
functions, and the reads of the connectors a principal may read and may use, and of those with the
connectable joined: what an act on a connection asks, and what a list of connectors shows.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Literal

from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.providers import ConnectorCardinality, ConnectorDescriptor
from tai42_contract.connectors.types import get_connector_type
from tai42_contract.errors import CallerFacingError
from tai42_contract.ownership import OwnedRecord, OwnershipAct, RecordDisabledError
from tai42_kit.registry import StagedGeneration

logger = logging.getLogger(__name__)

# Code-side mirror of the connector_category seed rows in the init SQL.
# register_connector validates registry entries against it because
# registration runs during boot/reload, before the DB is reachable. A connector's
# category is a foreign key into connector_category, so an entry must name a
# seeded category.
SEED_CATEGORY_IDS = (
    "communication",
    "productivity",
    "dev-tools",
    "data",
    "ai-ml",
    "other",
)


class ConnectorRegistrationError(ValueError, CallerFacingError):
    """A manifest ``connectors`` entry the registry refuses: its id is taken, or its category is not a seeded one."""


#: Why a principal may not do an act on a connector.
type ConnectorRefusal = ConnectorOutOfReachError | RecordDisabledError


@dataclass(frozen=True)
class MarketplaceSource:
    """An installed item that declares its connector, and the plugin the item is of."""

    item: str
    plugin: str
    kind: Literal["marketplace"] = "marketplace"


@dataclass(frozen=True)
class CustomSource:
    """A custom connector's record, of the connector type ``type``."""

    type: str
    kind: Literal["custom"] = "custom"


@dataclass(frozen=True)
class ConnectorEntry:
    """One connector of the registry: its declaration, where it comes from and the words it is shown under.

    ``name`` is the prefix its servers' tools are served under.
    """

    descriptor: ConnectorDescriptor
    name: str
    source: MarketplaceSource | CustomSource
    display_name: str
    description: str
    icon_url: str | None

    @property
    def cardinality(self) -> ConnectorCardinality:
        """How many connections of the connector a principal may hold."""
        return self.descriptor.cardinality

    @property
    def listed_by_its_write(self) -> bool:
        """Whether its servers are listed by its owner's write of the record alone, never with a connection."""
        if not isinstance(self.source, CustomSource):
            return False
        connector_type = get_connector_type(self.source.type)
        return connector_type is not None and connector_type.listing == "write"


@dataclass(frozen=True, slots=True)
class ConnectorUse:
    """The answer, read for one call, that ``principal`` may use the connector."""

    connector_id: str
    principal: str


# -- Registry ----------------------------------------------------------------
# The reload seam calls register_connector for each manifest ``connectors`` entry.
# The COMMITTED generation is what the request path (directory, resolver) reads; an
# epoch build stages into a fresh generation promoted atomically on success and
# dropped on failure — so a failed build leaves the live directory untouched.

_GENERATION: StagedGeneration[dict[str, ConnectorEntry]] = StagedGeneration(dict)


def register_connector(entry: InstalledConnector) -> None:
    """Register an installed item's connector in the write-target generation.

    A duplicate id and an unseeded category raise :class:`ConnectorRegistrationError`.
    """
    target = _GENERATION.write_target()
    connector_id = entry.connector.id
    if connector_id in target:
        raise ConnectorRegistrationError(f"connector {connector_id!r} already registered")
    if entry.connector.category not in SEED_CATEGORY_IDS:
        raise ConnectorRegistrationError(
            f"connector {connector_id!r} category {entry.connector.category!r} is not "
            f"a seed category (expected one of {', '.join(SEED_CATEGORY_IDS)})"
        )
    target[connector_id] = ConnectorEntry(
        descriptor=entry.connector,
        name=connector_id,
        source=MarketplaceSource(item=entry.item, plugin=entry.plugin),
        display_name=entry.display_name,
        description=entry.description,
        icon_url=entry.icon_url,
    )
    logger.info("connectors: registered connector %s of item %s", connector_id, entry.item)


def hold_custom_connectors(entries: Iterable[ConnectorEntry], *, connector_id: str | None = None) -> None:
    """Hold ``entries`` in the write-target generation in place of its custom connectors, or of ``connector_id`` alone.

    A custom connector among those with no entry is held no more.
    """
    target = _GENERATION.write_target()
    for held_id, held in list(target.items()):
        if isinstance(held.source, CustomSource) and connector_id in (None, held_id):
            del target[held_id]
    target.update({entry.descriptor.id: entry for entry in entries})


def reset_registry() -> None:
    """Clear the write-target registry.

    The target is the STAGED generation while a build is staging (``start()`` clears the fresh
    staged map before re-registering the manifest's ``connectors`` entries, never the committed
    one), else the committed map (boot, test isolation).
    """
    _GENERATION.write_target().clear()


def registrations_fresh() -> AbstractContextManager[None]:
    """Run the block on no installed connectors and no staging; on exit those of entry are back."""
    return _GENERATION.fresh()


def not_installed_message(connector_id: str) -> str:
    """The refusal text for a connector no installed item ships."""
    return f"connector {connector_id} is not installed"


def get_connector(connector_id: str) -> ConnectorEntry:
    """The connector from the COMMITTED generation — the request-path accessor.

    Raises ``KeyError`` when no installed item ships ``connector_id``.
    """
    entry = _GENERATION.committed().get(connector_id)
    if entry is None:
        raise KeyError(not_installed_message(connector_id))
    return entry


def get_connector_staged(connector_id: str) -> ConnectorEntry:
    """The connector from the generation in force where the caller runs.

    The STAGED generation while a build is staging (the one being built), else the committed one.
    """
    entry = _GENERATION.write_target().get(connector_id)
    if entry is None:
        raise KeyError(not_installed_message(connector_id))
    return entry


def list_connectors() -> list[ConnectorEntry]:
    """Every COMMITTED connector, whoever asks."""
    return list(_GENERATION.committed().values())


def list_connectors_staged() -> list[ConnectorEntry]:
    """Every connector in the STAGED generation if a build is staging, else the committed one."""
    return list(_GENERATION.write_target().values())


def list_installed_connectors_staged() -> list[ConnectorEntry]:
    """Every installed item's connector in the STAGED generation if a build is staging, else the committed one."""
    return [entry for entry in list_connectors_staged() if isinstance(entry.source, MarketplaceSource)]


def everyones_connectors() -> dict[str, ConnectorEntry]:
    """The committed connectors everyone may read and use, by id: an installed item's."""
    return {
        connector_id: entry
        for connector_id, entry in _GENERATION.committed().items()
        if isinstance(entry.source, MarketplaceSource)
    }


def _custom_connectors() -> dict[str, ConnectorEntry]:
    return {
        connector_id: entry
        for connector_id, entry in _GENERATION.committed().items()
        if isinstance(entry.source, CustomSource)
    }


async def _custom_permitting(
    principal: str | None, act: OwnershipAct, records: Collection[tuple[str, OwnedRecord]] | None = None
) -> dict[str, ConnectorEntry]:
    """The committed custom connectors ``principal`` may do ``act`` on, by id; one read, none where none is held.

    ``records``, the stored ones asked of by id, are judged in place of the read where the caller has made it.
    """
    custom = _custom_connectors()
    if not custom:
        return {}
    # Imported here: the custom connectors' modules import this one.
    from tai42_skeleton.connectors.custom.reach import permitted_connectors

    permitted = await permitted_connectors(principal, act, records=records)
    return {connector_id: entry for connector_id, entry in custom.items() if connector_id in permitted}


async def connectors_in_reach(
    principal: str | None, *, records: Collection[tuple[str, OwnedRecord]] | None = None
) -> dict[str, ConnectorEntry]:
    """The committed connectors ``principal`` may read, by id: everyone's, and the custom ones in their reach.

    Those are their own, disabled or not, and the enabled ones shared with them. ``records`` are the
    stored custom connectors asked of, by id, where the caller has read them; without it every one's ownership is
    read.
    """
    return everyones_connectors() | await _custom_permitting(principal, OwnershipAct.READ, records)


async def connectors_usable(principal: str | None) -> dict[str, ConnectorEntry]:
    """The committed connectors ``principal`` may use, by id: those in their reach less every disabled one."""
    return everyones_connectors() | await _custom_permitting(principal, OwnershipAct.USE)


async def connectors_shown(principal: str | None) -> dict[str, ConnectorEntry]:
    """The committed connectors a list shows ``principal``, by id: those in their reach, then the connectable."""
    in_reach = await connectors_in_reach(principal)
    return in_reach | await connectable_connectors(principal, _GENERATION.committed().keys() - in_reach.keys())


type ThingsConnectorsRead = Callable[[str, Mapping[str, ConnectorEntry]], Awaitable[set[str]]]

_connectors_through_things: ThingsConnectorsRead | None = None


def install_connectors_through_things(value: ThingsConnectorsRead) -> None:
    """Install the read of the ids, among the connectors given, a principal reaches through a thing they may use."""
    global _connectors_through_things
    _connectors_through_things = value


def connectors_through_things() -> ThingsConnectorsRead:
    """The installed read of the connectors a principal reaches through things; none installed raises."""
    if _connectors_through_things is None:
        raise RuntimeError("connectors_through_things is not installed")
    return _connectors_through_things


async def connectable_connectors(principal: str | None, connector_ids: Collection[str]) -> dict[str, ConnectorEntry]:
    """The committed connectors among ``connector_ids``, none ``principal``'s own to use, connectable for them.

    A thing they may use holds a tool of each with its owner's right.
    """
    committed = _GENERATION.committed()
    asked = {connector_id: committed[connector_id] for connector_id in connector_ids if connector_id in committed}
    if principal is None or not asked:
        return {}
    through = await connectors_through_things()(principal, asked)
    return {connector_id: entry for connector_id, entry in asked.items() if connector_id in through}


async def _connectors_to_connect(principal: str | None, connector_ids: Collection[str]) -> dict[str, ConnectorEntry]:
    """Those of ``connector_ids`` ``principal`` may use or that are connectable for them."""
    usable = everyones_connectors()
    if any(each not in usable for each in connector_ids):
        usable = await connectors_usable(principal)
    own = {connector_id: usable[connector_id] for connector_id in connector_ids if connector_id in usable}
    return own | await connectable_connectors(principal, [each for each in connector_ids if each not in own])


async def connector_refusals(
    connector_ids: Iterable[str], principal: str | None, act: OwnershipAct
) -> dict[str, ConnectorRefusal]:
    """Why ``principal`` may not do ``act`` on each of ``connector_ids``, none of which they may.

    A custom connector that is their own or shared with them is disabled
    (:class:`~tai42_contract.ownership.RecordDisabledError`); any other is out of their reach
    (:class:`~tai42_contract.connectors.errors.ConnectorOutOfReachError`).
    """
    refusals: dict[str, ConnectorRefusal] = {each: ConnectorOutOfReachError(each) for each in connector_ids}
    custom = refusals.keys() & _custom_connectors().keys()
    if not custom:
        return refusals
    # Imported here: the custom connectors' modules import this one.
    from tai42_skeleton.connectors.custom.reach import disabled_connectors

    return refusals | await disabled_connectors(custom, principal, act)


async def usable_connector(
    connector_id: str, principal: str | None, *, admitted: ConnectorUse | None = None
) -> ConnectorEntry:
    """The connector an act of ``principal`` makes, re-makes or uses a connection of.

    One they may not use, and that is not connectable for them, raises its :data:`ConnectorRefusal`.
    ``admitted``, what the act's call has read already, is not read again where it is of the two asked.
    """
    held = _GENERATION.committed().get(connector_id)
    read = admitted is not None and (admitted.connector_id, admitted.principal) == (connector_id, principal)
    if read and held is not None:
        return held
    entry = (await _connectors_to_connect(principal, [connector_id])).get(connector_id)
    if entry is None:
        raise (await connector_refusals([connector_id], principal, OwnershipAct.USE))[connector_id]
    return entry


async def written_connector(connector: str, principal: str | None) -> str:
    """The id of the connector ``principal`` writes as ``connector``: an id, else a name.

    A name of none they read, of none that is disabled or connectable for them, is answered as written, so the
    refusal it then meets tells nothing of the connector that has it.
    """
    committed = _GENERATION.committed()
    if connector in committed:
        return connector
    named = next((connector_id for connector_id, entry in committed.items() if entry.name == connector), None)
    if named is None or named in await connectors_in_reach(principal):
        return named or connector
    refusal = (await connector_refusals([named], principal, OwnershipAct.READ))[named]
    known = isinstance(refusal, RecordDisabledError) or await connectable_connectors(principal, [named])
    return named if known else connector


async def unusable_connectors(
    connector_ids: Iterable[str], principal: str | None, *, shown: Mapping[str, ConnectorEntry] | None = None
) -> dict[str, str]:
    """Those of ``connector_ids`` :func:`usable_connector` refuses ``principal``, each with its refusal.

    ``shown``, what :func:`connectors_shown` answered ``principal``, says which are connectable; without it the
    things they may use are read for that.
    """
    asked = list(connector_ids)
    if shown is None:
        served = await _connectors_to_connect(principal, asked)
    else:
        in_reach = await connectors_in_reach(principal)
        connectable = {connector_id: each for connector_id, each in shown.items() if connector_id not in in_reach}
        served = await connectors_usable(principal) | connectable
    refused = [connector_id for connector_id in asked if connector_id not in served]
    refusals = await connector_refusals(refused, principal, OwnershipAct.USE)
    return {connector_id: str(refusal) for connector_id, refusal in refusals.items()}


def begin_staging() -> None:
    """Open a fresh staged generation the epoch build registers into."""
    _GENERATION.begin()


def commit_staging() -> None:
    """Promote the staged generation to committed in one reference assignment; a no-op when none is open."""
    _GENERATION.commit()


def abort_staging() -> None:
    """Drop the staged generation on a failed build; a no-op when none is open."""
    _GENERATION.abort()
