"""Connector registry — the engine's in-memory map of the connectors the installed items ship.

The directory endpoint reads the registry, so installing an item with a connector needs no UI
change. The skeleton ships no concrete connector: registration is manifest-driven. Each
``connectors`` entry in the manifest (an :class:`~tai42_contract.connectors.InstalledConnector`,
written by the item's install) is registered through
``tai42_app.connectors.register_connector(entry)`` during boot/reload, which forwards to
:func:`register_connector` here. Entries are validated when built so a misconfigured connector
fails deployment loudly rather than at first user click.

This module owns only the registry STATE (the code-built generations) and the registration /
lookup functions.
"""

from __future__ import annotations

import logging
from contextlib import AbstractContextManager

from tai42_contract.connectors.installed import InstalledConnector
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


# -- Registry ----------------------------------------------------------------
# The reload seam calls register_connector for each manifest ``connectors`` entry.
# The COMMITTED generation is what the request path (directory, resolver) reads; an
# epoch build stages into a fresh generation promoted atomically on success and
# dropped on failure — so a failed build leaves the live directory untouched.

_GENERATION: StagedGeneration[dict[str, InstalledConnector]] = StagedGeneration(dict)


def register_connector(entry: InstalledConnector) -> None:
    """Register ``entry`` in the write-target generation, rejecting a duplicate id or unseeded category."""
    target = _GENERATION.write_target()
    connector_id = entry.connector.id
    if connector_id in target:
        raise ValueError(f"connector {connector_id!r} already registered")
    if entry.connector.category not in SEED_CATEGORY_IDS:
        raise ValueError(
            f"connector {connector_id!r} category {entry.connector.category!r} is not "
            f"a seed category (expected one of {', '.join(SEED_CATEGORY_IDS)})"
        )
    target[connector_id] = entry
    logger.info("connectors: registered connector %s of item %s", connector_id, entry.item)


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


def get_connector(connector_id: str) -> InstalledConnector:
    """The installed connector from the COMMITTED generation — the request-path accessor.

    Raises ``KeyError`` when no installed item ships ``connector_id``.
    """
    entry = _GENERATION.committed().get(connector_id)
    if entry is None:
        raise KeyError(not_installed_message(connector_id))
    return entry


def get_connector_staged(connector_id: str) -> InstalledConnector:
    """The installed connector from the generation in force where the caller runs.

    The STAGED generation while a build is staging (the one being built), else the committed one.
    """
    entry = _GENERATION.write_target().get(connector_id)
    if entry is None:
        raise KeyError(not_installed_message(connector_id))
    return entry


def list_connectors() -> list[InstalledConnector]:
    """Every COMMITTED installed connector — the request-path directory view."""
    return list(_GENERATION.committed().values())


def list_connectors_staged() -> list[InstalledConnector]:
    """Every installed connector in the STAGED generation if a build is staging, else the committed one."""
    return list(_GENERATION.write_target().values())


def begin_staging() -> None:
    """Open a fresh staged generation the epoch build registers into."""
    _GENERATION.begin()


def commit_staging() -> None:
    """Promote the staged generation to committed in one reference assignment; a no-op when none is open."""
    _GENERATION.commit()


def abort_staging() -> None:
    """Drop the staged generation on a failed build; a no-op when none is open."""
    _GENERATION.abort()
