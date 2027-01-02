"""Connector registry: register_connector / lookup + reset hook."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from tai42_contract.connectors import ConnectorOutOfReachError
from tai42_kit.db import discover_migrations

from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.providers.registry import (
    SEED_CATEGORY_IDS,
    ConnectorEntry,
    ConnectorRegistrationError,
    MarketplaceSource,
    connectable_connectors,
    connectors_in_reach,
    connectors_usable,
    get_connector,
    get_connector_staged,
    list_connectors,
    register_connector,
    usable_connector,
)
from tai42_skeleton.db.discovery import skeleton_migrations_dir

from .conftest import installed, make_oauth_descriptor


def load_ddl() -> str:
    """The skeleton baseline migration's SQL — the single home of the seeded
    ``connector_category`` rows this test cross-checks against the register-time
    allow-list."""
    return discover_migrations(skeleton_migrations_dir())[0].sql


@pytest.fixture(autouse=True)
def _isolate_registry() -> Iterator[None]:
    """Run each test on no installed connectors; those of entry are back after it."""
    with registry.registrations_fresh():
        yield


def test_register_and_get():
    descriptor = make_oauth_descriptor()
    shipped = installed(descriptor, item="acme_item")
    register_connector(shipped)
    entry = get_connector("acme")
    assert entry == ConnectorEntry(
        descriptor=shipped.connector,
        name="acme",
        source=MarketplaceSource(kind="marketplace", item="acme_item", plugin="acme_item"),
        display_name=shipped.display_name,
        description=shipped.description,
        icon_url=shipped.icon_url,
    )
    assert entry.cardinality == shipped.cardinality
    assert get_connector_staged("acme") is entry
    assert list_connectors() == [entry]


@pytest.mark.parametrize("principal", ["alice", None])
async def test_an_installed_connector_is_in_everyone_s_reach(principal: str | None):
    register_connector(installed(make_oauth_descriptor()))
    held = {"acme": get_connector("acme")}
    assert await connectors_in_reach(principal) == held
    assert await connectors_usable(principal) == held
    assert await usable_connector("acme", principal) is held["acme"]


async def test_the_reach_reads_answer_over_the_committed_connectors():
    register_connector(installed(make_oauth_descriptor()))
    registry.begin_staging()
    try:
        register_connector(installed(make_oauth_descriptor(connector_id="inside")))
        assert set(await connectors_in_reach("alice")) == {"acme"}
        assert set(await connectors_usable("alice")) == {"acme"}
    finally:
        registry.abort_staging()


async def test_a_connector_out_of_reach_is_not_there():
    with pytest.raises(ConnectorOutOfReachError, match="connector nope is not yours or does not exist"):
        await usable_connector("nope", "alice")


def test_register_duplicate_raises():
    register_connector(installed(make_oauth_descriptor()))
    with pytest.raises(ConnectorRegistrationError, match="already registered"):
        register_connector(installed(make_oauth_descriptor()))


def test_register_rejects_non_seed_category():
    desc = make_oauth_descriptor()
    object.__setattr__(desc, "category", "not-a-seed-category")
    with pytest.raises(ConnectorRegistrationError, match=r"not.*a seed category"):
        register_connector(installed(desc))


def test_get_connector_not_installed_raises_keyerror():
    with pytest.raises(KeyError, match="connector nope is not installed"):
        get_connector("nope")


def test_reset_registry_clears():
    register_connector(installed(make_oauth_descriptor()))
    registry.reset_registry()
    with pytest.raises(KeyError):
        get_connector("acme")


def test_registrations_fresh_runs_the_block_on_no_connector_and_gives_entry_back():
    register_connector(installed(make_oauth_descriptor()))
    entry = get_connector("acme")

    with registry.registrations_fresh():
        assert list_connectors() == []
        register_connector(installed(make_oauth_descriptor(connector_id="inside")))

    assert list_connectors() == [entry]


async def test_a_read_of_the_connectable_raises_while_nothing_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    register_connector(installed(make_oauth_descriptor()))
    monkeypatch.setattr(registry, "_connectors_through_things", None)
    with pytest.raises(RuntimeError, match="connectors_through_things is not installed"):
        await connectable_connectors("user:alice", ["acme"])


def _seed_category_ids_from_ddl() -> set[str]:
    """The ids of the ``connector_category`` seed rows in the init SQL."""
    ddl = load_ddl()
    match = re.search(
        r"INSERT INTO connector_category[^;]*?VALUES(?P<rows>.*?);",
        ddl,
        re.DOTALL,
    )
    assert match is not None, "connector_category seed INSERT not found in init SQL"
    return set(re.findall(r"\(\s*'([^']+)'", match.group("rows")))


def test_seed_category_ids_match_init_sql():
    """``SEED_CATEGORY_IDS`` (the register-time category allow-list) must stay in
    lockstep with the ``connector_category`` rows the init SQL seeds — a connector's
    category is a foreign key into that table, so any drift would let a descriptor
    register against a category the database rejects (or vice versa)."""
    assert set(SEED_CATEGORY_IDS) == _seed_category_ids_from_ddl()
