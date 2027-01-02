"""Structural tests for the skeleton baseline migration (``0001_baseline.sql``).

Loads the packaged chain through the kit runner (the same discovery production
uses) and asserts the single-namespace connector shape, the role_audit
append-only triggers, the tool-metadata overlay, the runs index, and — the
migration-model invariant — that every column, CHECK, and index lives INSIDE the
``CREATE TABLE`` body of the single baseline, with no ``ALTER`` backfill: the
marketplace version-stamp columns, the descriptor-only ``spec`` source value, and
the ``route_mounts`` map are all folded in, never added by a later ALTER.
"""

import re

from tai42_contract.connectors.models import ConnectionFacts
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.media_formats import MediaConversionRecord
from tai42_contract.ownership import OwnedRecord
from tai42_contract.publications import PublicationSettings
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE
from tai42_kit.db import discover_migrations

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.db.discovery import skeleton_migrations_dir


def _baseline_sql() -> str:
    scripts = discover_migrations(skeleton_migrations_dir())
    assert scripts, "the skeleton chain must ship at least the baseline migration"
    return scripts[0].sql


def _table_block(table: str) -> str:
    """Return the text of ``table``'s CREATE TABLE (...) body."""
    match = re.search(rf"CREATE TABLE IF NOT EXISTS {table}\s*\((.*?)\n\);", _baseline_sql(), re.DOTALL)
    assert match is not None, f"{table} table not found in the baseline"
    return match.group(1)


def test_baseline_returns_nonempty_schema() -> None:
    ddl = _baseline_sql()
    assert isinstance(ddl, str)
    assert "CREATE TABLE IF NOT EXISTS connector_connections" in ddl


def test_token_store_primary_key_collapses_to_connection_id() -> None:
    block = _table_block("connector_connections")
    # Single-column PK on connection_id; no composite (client_name, connection_id) PK — the store is de-tenanted.
    assert re.search(r"PRIMARY KEY\s*\(\s*connection_id\s*\)", block) is not None
    assert "PRIMARY KEY (client_name" not in block


def test_token_store_has_no_tenant_columns() -> None:
    block = _table_block("connector_connections")
    for forbidden in ("client_name", "tenant_id", "tenant"):
        assert forbidden not in block, f"de-tenant violated: `{forbidden}` present in connector_connections"


def test_a_connection_has_a_column_for_every_fact() -> None:
    columns = {line.split()[0].strip('"') for line in _table_block("connector_connections").strip().splitlines()}
    # A connection is always enabled, so nothing keeps it.
    assert set(ConnectionFacts.model_fields) - columns == {"enabled"}


def test_the_claims_of_a_connection_are_each_a_unique_index() -> None:
    indexes = dict(
        re.findall(
            r"CREATE UNIQUE INDEX IF NOT EXISTS (connector_connections_\w+)\s+ON connector_connections (.*?);",
            _baseline_sql(),
            re.DOTALL,
        )
    )
    assert {name: " ".join(index.split()) for name, index in indexes.items()} == {
        "connector_connections_private_slot": "(connector_id, owner) WHERE single AND visibility = 'private'",
        "connector_connections_shared_slot": "(connector_id) WHERE single AND visibility = 'shared'",
        "connector_connections_account": (
            "(connector_id, account_identity) "
            "WHERE single IS NULL AND state <> 'revoked' AND account_identity IS NOT NULL"
        ),
    }


def test_a_mounted_server_has_one_settings_row() -> None:
    assert "UNIQUE NULLS NOT DISTINCT (connector_id, sub_service)" in _table_block("mounted_server_settings")


def test_a_custom_connector_has_a_column_for_every_field_and_one_for_its_ownership() -> None:
    lines = [line.split() for line in _table_block("custom_connectors").strip().splitlines()]
    columns = {words[0] for words in lines if words[0] not in ("PRIMARY", "CONSTRAINT")}
    assert columns == set(CustomConnectorRecord.model_fields) - set(OwnedRecord.model_fields) | {"ownership"}


def test_a_custom_connectors_name_is_one_records() -> None:
    assert "CONSTRAINT custom_connectors_name_unique UNIQUE (name)" in _table_block("custom_connectors")


def test_header_names_the_skeleton_baseline() -> None:
    ddl = _baseline_sql()
    assert "Nexus Platform" not in ddl
    assert "skeleton component" in ddl


def test_role_audit_append_only_triggers_present() -> None:
    """The baseline wires the three role_audit append-only triggers onto the
    versioned-document tables — the DB-level guard that a comment alone cannot give.
    Text-level guard so removing/renaming a trigger fails without a live Postgres."""
    ddl = _baseline_sql()
    # Trigger functions (idempotent CREATE OR REPLACE) and their row triggers.
    for name in (
        "versioned_document_versions_role_audit_immutable",
        "versioned_documents_role_audit_no_delete",
        "versioned_documents_role_audit_guard_update",
    ):
        assert f"CREATE OR REPLACE FUNCTION {name}()" in ddl, f"missing trigger function {name}"
        assert f"DROP TRIGGER IF EXISTS trg_{name}" in ddl, f"missing idempotent drop for trg_{name}"
        assert f"CREATE TRIGGER trg_{name}" in ddl, f"missing trigger trg_{name}"

    # The immutability trigger fires on both UPDATE and DELETE of version rows;
    # the doc-delete guard on DELETE; the update guard on UPDATE.
    assert "BEFORE UPDATE OR DELETE ON versioned_document_versions" in ddl
    assert "BEFORE DELETE ON versioned_documents" in ddl
    assert "BEFORE UPDATE ON versioned_documents" in ddl
    # Every guard keys strictly on kind='role_audit' — no other kind is affected.
    assert ddl.count("'role_audit'") >= 3


def test_marketplace_version_stamps_are_folded_into_create_table() -> None:
    """The ``contract_version`` / ``skeleton_version`` columns live INSIDE the
    ``CREATE TABLE marketplace_installs`` body, with no ``ALTER TABLE ... ADD COLUMN
    IF NOT EXISTS`` backfill. Text-level guard so an ALTER — or a dropped column —
    fails without a live Postgres."""
    ddl = _baseline_sql()
    block = _table_block("marketplace_installs")
    for column in ("contract_version", "skeleton_version"):
        assert re.search(rf"\b{column}\s+TEXT", block) is not None, f"{column} must be in the CREATE TABLE body"
    assert "ADD COLUMN" not in ddl, "the baseline must not carry an ALTER ... ADD COLUMN backfill"


def test_marketplace_route_mounts_is_folded_into_create_table() -> None:
    """The per-item mount-base map (``route_mounts``) is a JSONB column folded INTO
    the ``CREATE TABLE marketplace_installs`` body, NOT NULL with an empty-object
    default so a row written before an operator remaps reads as "no overrides"."""
    block = _table_block("marketplace_installs")
    assert re.search(r"\broute_mounts\s+JSONB\s+NOT NULL\s+DEFAULT\s+'\{\}'::jsonb", block) is not None, (
        "route_mounts must be a NOT NULL JSONB column defaulting to '{}'::jsonb in the CREATE TABLE body"
    )


def test_tool_meta_overlay_tables_present() -> None:
    """The tool-metadata overlay ships two plain tables: a folder tree and a
    per-tool row. Text-level guards so a dropped/renamed table or a lost
    invariant fails without a live Postgres."""
    ddl = _baseline_sql()
    assert "CREATE TABLE IF NOT EXISTS tool_folders" in ddl
    assert "CREATE TABLE IF NOT EXISTS tool_meta" in ddl


def test_tool_folders_root_name_uniqueness_uses_nulls_not_distinct() -> None:
    """Root folders have `parent_id IS NULL`; without `NULLS NOT DISTINCT` the
    default unique would never fire for them, silently allowing duplicate root
    names. The modifier is REQUIRED on the sibling-name uniqueness constraint."""
    block = _table_block("tool_folders")
    assert re.search(r"UNIQUE\s+NULLS NOT DISTINCT\s*\(\s*parent_id\s*,\s*name\s*\)", block) is not None


def test_tool_meta_has_badges_array_column() -> None:
    """`tool_meta.badges` is a NOT NULL TEXT[] defaulting to the empty array — the
    operator-overlay half of a tool's informational capability badges, folded into
    the CREATE TABLE body (no ALTER backfill). Text-level guard so a dropped/renamed
    column fails without a live Postgres."""
    block = _table_block("tool_meta")
    assert re.search(r"\bbadges\s+TEXT\[\]\s+NOT NULL\s+DEFAULT\s+'\{\}'", block) is not None, (
        "badges must be a NOT NULL TEXT[] column defaulting to '{}' in the CREATE TABLE body"
    )


def test_tool_meta_hidden_is_nullable_tristate() -> None:
    """`tool_meta.hidden` is a NULLABLE boolean — the tri-state that lets NULL mean
    "defer to the plugin-declared visibility" while TRUE/FALSE force it. A
    NOT-NULL column could not express the defer state."""
    block = _table_block("tool_meta")
    hidden_line = next(line for line in block.splitlines() if line.strip().startswith("hidden"))
    assert "NOT NULL" not in hidden_line


# ---------------------------------------------------------------------------
# Marketplace `source` CHECK — the descriptor-only `spec` channel
# ---------------------------------------------------------------------------


def test_baseline_source_check_admits_spec() -> None:
    """The install-attribution ``source`` CHECK admits the descriptor-only ``spec``
    channel alongside ``pypi``/``github``, folded into the ``CREATE TABLE`` body (no ALTER
    that widens a live constraint). Text-level guard so a narrowed CHECK fails without a
    live Postgres."""
    block = _table_block("marketplace_installs")
    assert re.search(r"CHECK\s*\(\s*source IN \('pypi', 'github', 'spec'\)\s*\)", block) is not None


# ---------------------------------------------------------------------------
# Runs index — the platform-side runs-enumeration table
# ---------------------------------------------------------------------------


def test_run_index_table_columns_present() -> None:
    """The runs-index row carries the enumeration columns: identity, run kind and door, the
    principal and key, the preset identity+version, the deep-link trace id, the turn's
    session and turn, the outcome and the error, the start/end window, the cost figures, the attempts
    and the connections. Text-level guards so a dropped/renamed column fails without a
    live Postgres."""
    block = _table_block("run_index")
    assert re.search(r"\brun_id\s+TEXT\s+NOT NULL", block) is not None
    assert re.search(r"\bkind\s+TEXT\s+NOT NULL", block) is not None
    assert re.search(r"\bdoor\s+TEXT\s+NOT NULL", block) is not None
    for jsonb in ("attempts", "connections", "resumed_interactions"):
        assert re.search(rf"\b{jsonb}\s+JSONB\s+NOT NULL\s+DEFAULT '\[\]'::jsonb", block) is not None, jsonb
    # The identity, preset, trace, turn, correlation and cost columns are NULLABLE (the
    # platform's own runs carry no principal, a plain dispatch no preset, a tool run no turn).
    nullable_columns = (
        "principal",
        "key",
        "preset_name",
        "preset_version",
        "trace_id",
        "session_id",
        "turn",
        "interaction_id",
        "error",
        "cost_usd",
        "input_tokens",
        "output_tokens",
    )
    for nullable in nullable_columns:
        line = next(ln for ln in block.splitlines() if ln.strip().startswith(nullable))
        assert "NOT NULL" not in line, f"{nullable} must be nullable"
    assert re.search(r"\bstarted_at\s+TIMESTAMPTZ\s+NOT NULL", block) is not None
    ended_line = next(ln for ln in block.splitlines() if ln.strip().startswith("ended_at"))
    assert "NOT NULL" not in ended_line


def test_run_index_run_id_is_primary_key() -> None:
    block = _table_block("run_index")
    assert re.search(r"PRIMARY KEY\s*\(\s*run_id\s*\)", block) is not None


def test_run_calls_holds_one_row_per_entry_that_goes_with_its_run() -> None:
    """A nested call's entry is a ``JSON`` row of its own, ordered by its position and removed with its run."""
    block = _table_block("run_calls")
    cascade = r"\brun_id\s+TEXT\s+NOT NULL REFERENCES run_index \(run_id\) ON DELETE CASCADE"
    assert re.search(cascade, block) is not None
    assert re.search(r"\bposition\s+BIGINT\s+GENERATED ALWAYS AS IDENTITY", block) is not None
    assert re.search(r"\bentry\s+JSON\s+NOT NULL", block) is not None
    assert re.search(r"PRIMARY KEY\s*\(\s*run_id,\s*position\s*\)", block) is not None


def test_run_index_outcome_check_pins_the_vocabulary() -> None:
    """The outcome column is CHECK-constrained to the closed run vocabulary, so a bad
    outcome can never be persisted."""
    block = _table_block("run_index")
    assert re.search(r"outcome\s+TEXT\s+NOT NULL\s+DEFAULT\s+'running'", block) is not None
    match = re.search(r"CHECK\s*\(outcome IN \(([^)]*)\)\)", block)
    assert match is not None, "run_index must CHECK-constrain outcome"
    values = {v.strip().strip("'") for v in match.group(1).split(",")}
    assert values == {"running", "success", "error", "parked", "aborted"}


def test_run_index_ships_the_filter_and_page_indexes() -> None:
    """The list/prune paths need a ``started_at`` DESC index and the
    principal/key/preset/session/interaction/trace indexes; text-level guards so a dropped
    index fails without a live Postgres."""
    ddl = _baseline_sql()
    assert "CREATE INDEX IF NOT EXISTS run_index_started_at_idx" in ddl
    assert "CREATE INDEX IF NOT EXISTS run_index_preset_idx" in ddl
    assert "CREATE INDEX IF NOT EXISTS run_index_principal_idx" in ddl
    assert "CREATE INDEX IF NOT EXISTS run_index_key_idx" in ddl
    assert "CREATE INDEX IF NOT EXISTS run_index_session_idx" in ddl
    assert "CREATE INDEX IF NOT EXISTS run_index_interaction_idx" in ddl
    assert "CREATE INDEX IF NOT EXISTS run_index_trace_idx" in ddl


def test_run_index_kind_check_pins_the_run_kinds() -> None:
    block = _table_block("run_index")
    match = re.search(r"CHECK\s*\(kind IN \(([^)]*)\)\)", block)
    assert match is not None, "run_index must CHECK-constrain kind"
    assert {v.strip().strip("'") for v in match.group(1).split(",")} == {"tool", "model-call", "turn"}


def test_session_events_ship_the_per_event_index() -> None:
    """The log's reads of one named event, newest by ``seq``, read the ``(session_id, event, seq)`` index."""
    ddl = _baseline_sql()
    assert "CREATE INDEX IF NOT EXISTS session_events_event_idx ON session_events (session_id, event, seq)" in ddl


def test_session_events_ship_the_per_turn_index() -> None:
    """A turn's pending asks and their ends are read off the ``(session_id, turn, event)`` index."""
    ddl = _baseline_sql()
    assert "CREATE INDEX IF NOT EXISTS session_events_turn_idx ON session_events (session_id, turn, event)" in ddl


# ---------------------------------------------------------------------------
# Person limits and ownership acts
# ---------------------------------------------------------------------------


def test_person_limits_share_with_everyone_is_nullable() -> None:
    """A row that sets no switch holds NULL, the deployment default, as every other column of the row does."""
    block = _table_block("person_limits")
    assert re.search(r"^\s*share_with_everyone\s+BOOLEAN,$", block, re.MULTILINE) is not None


def test_person_limits_holds_a_nullable_column_for_each_limit_on_publications() -> None:
    block = _table_block("person_limits")
    for column in ("max_publications", "max_apps", "max_publication_version_bytes"):
        assert re.search(rf"^\s*{column}\s+BIGINT\s+CHECK \({column} > 0\),$", block, re.MULTILINE), column
    assert re.search(r"^\s*publish_not_live\s+BOOLEAN,$", block, re.MULTILINE) is not None


def test_a_media_conversion_has_a_column_for_every_field() -> None:
    lines = [line.split() for line in _table_block("media_conversions").strip().splitlines()]
    columns = {words[0] for words in lines if words[0] not in ("CONSTRAINT", "CHECK")}
    assert columns == set(MediaConversionRecord.model_fields)


def test_a_tool_stands_once_for_a_pair_in_a_list_and_a_pair_has_one_default_there() -> None:
    """The rows without an owner are one list to both, so each treats NULL owners as equal."""
    block = _table_block("media_conversions")
    assert "UNIQUE NULLS NOT DISTINCT (owner, from_format, to_format, tool)" in block
    assert "CHECK (from_format <> to_format)" in block
    index = re.search(r"CREATE UNIQUE INDEX IF NOT EXISTS media_conversions_default\s+ON (.*?);", _baseline_sql())
    assert index is not None
    assert index.group(1) == "media_conversions (owner, from_format, to_format) NULLS NOT DISTINCT WHERE is_default"


def test_principal_ends_holders_defaults_to_an_empty_list() -> None:
    block = _table_block("principal_ends")
    assert re.search(r"^\s*holders\s+JSONB\s+NOT NULL DEFAULT '\[\]'::jsonb,$", block, re.MULTILINE) is not None


def test_owner_transfers_landed_mark_is_null_until_set() -> None:
    block = _table_block("owner_transfers")
    assert re.search(r"^\s*landed_at\s+TIMESTAMPTZ,$", block, re.MULTILINE) is not None


# ---------------------------------------------------------------------------
# Sandbox profiles and variables
# ---------------------------------------------------------------------------


def test_the_default_sandbox_profile_is_seeded_as_the_deployment_s_and_everyone_s() -> None:
    """The seed's owner is the deployment's own principal and its name the one a record naming no profile runs under."""
    seed = re.search(r"INSERT INTO sandbox_profiles \(name, idle_seconds, ownership\) VALUES\n(.*)\n", _baseline_sql())
    assert seed is not None
    assert seed.group(1).strip() == (
        f"('{DEFAULT_SANDBOX_PROFILE}', 1800, "
        f'\'{{"owner": "{DEPLOYMENT_PRINCIPAL}", "visibility": "shared", "shared_with": "*", "enabled": true}}\')'
    )


def test_a_secret_variable_s_row_holds_no_clear_text() -> None:
    block = _table_block("variables")
    assert "CHECK (secret = (value IS NULL))" in block
    assert "CHECK (secret OR sealed_value IS NULL)" in block


# ---------------------------------------------------------------------------
# Publications
# ---------------------------------------------------------------------------


def _columns(table: str) -> set[str]:
    """The column names of ``table``."""
    names = {line.split()[0] for line in _table_block(table).strip().splitlines()}
    return names - {"PRIMARY", "CONSTRAINT"}


def test_a_publication_s_settings_row_holds_every_setting_and_the_test_token() -> None:
    assert _columns("publication_settings") == {"document_id", "test_token", *PublicationSettings.model_fields}


def test_a_custom_domain_is_one_publication_s() -> None:
    assert "CONSTRAINT publication_settings_domain_unique UNIQUE (domain)" in _table_block("publication_settings")


def test_an_app_has_one_row_per_lane() -> None:
    block = _table_block("publication_apps")
    assert "CHECK (lane IN ('live', 'test'))" in block
    assert "PRIMARY KEY (document_id, lane)" in block
    assert _columns("publication_apps") == {
        "document_id",
        "lane",
        "session",
        "held_version",
        "held_profile",
        "starting_since",
        "started_at",
        "start_outcome",
        "start_error",
        "start_output",
    }


def test_the_rows_of_a_publication_go_with_its_document() -> None:
    cascade = r"document_id\s+BIGINT\s+NOT NULL REFERENCES versioned_documents \(id\) ON DELETE CASCADE"
    for table in ("publication_settings", "publication_apps"):
        assert re.search(cascade, _table_block(table)) is not None, table
