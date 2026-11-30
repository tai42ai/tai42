"""Connector registry: register_connector / lookup + reset hook."""

from __future__ import annotations

import re

import pytest
from tai42_kit.db import discover_migrations

from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.providers.registry import (
    SEED_CATEGORY_IDS,
    get_connector,
    list_connectors,
    register_connector,
)
from tai42_skeleton.db import skeleton_migrations_dir

from .conftest import installed, make_oauth_descriptor


def load_ddl() -> str:
    """The skeleton baseline migration's SQL — the single home of the seeded
    ``connector_category`` rows this test cross-checks against the register-time
    allow-list."""
    return discover_migrations(skeleton_migrations_dir())[0].sql


@pytest.fixture(autouse=True)
def _isolate_registry():
    """Snapshot and restore the module-global registry around each test."""
    reg = dict(registry._GENERATION.committed())
    registry._GENERATION.committed().clear()
    yield
    registry._GENERATION.committed().clear()
    registry._GENERATION.committed().update(reg)


def test_register_and_get():
    entry = installed(make_oauth_descriptor(), item="acme_item")
    register_connector(entry)
    assert get_connector("acme") is entry
    assert entry in list_connectors()


def test_register_duplicate_raises():
    register_connector(installed(make_oauth_descriptor()))
    with pytest.raises(ValueError, match="already registered"):
        register_connector(installed(make_oauth_descriptor()))


def test_register_rejects_non_seed_category():
    desc = make_oauth_descriptor()
    object.__setattr__(desc, "category", "not-a-seed-category")
    with pytest.raises(ValueError, match=r"not.*a seed category"):
        register_connector(installed(desc))


def test_get_connector_not_installed_raises_keyerror():
    with pytest.raises(KeyError, match="connector nope is not installed"):
        get_connector("nope")


def test_reset_registry_clears():
    register_connector(installed(make_oauth_descriptor()))
    registry.reset_registry()
    with pytest.raises(KeyError):
        get_connector("acme")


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
