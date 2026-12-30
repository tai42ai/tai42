"""The variables' table and registration on a REAL Postgres.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, it fails.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from psycopg.errors import CheckViolation
from psycopg.types.json import Json
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError
from tai42_contract.variables import Variable
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from tai42_skeleton.variables.backup import export_variables, import_variables
from tai42_skeleton.variables.ownership import stored_variable, variable_registration
from tai42_skeleton.variables.store import (
    SealedValue,
    StoredVariable,
    create_variable,
    delete_variable,
    list_sealed_values,
    list_variables,
    read_every_variable,
    read_variables,
    restore_variables,
    rewrite_sealed_value,
    write_variable_value,
)

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


async def _insert(name: str, *, value: str | None = None, sealed: bytes | None = None, owner: str = "alice") -> None:
    await execute_store_sql(
        "INSERT INTO variables (name, secret, value, sealed_value, ownership) VALUES (%s, %s, %s, %s, %s)",
        (name, value is None, value, sealed, Json({"owner": owner})),
    )


@pytest.fixture(autouse=True)
async def variables() -> AsyncIterator[None]:
    """Alice's plain ``REGION``, her secrets ``TOKEN`` and the emptied ``BARE``, and bob's ``THEIRS``."""
    require_real_pg("the real table, its checks and bytea")
    reset_all_settings()
    await apply_platform_chains()
    await _insert("REGION", value="north")
    await _insert("TOKEN", sealed=b"sealed")
    await _insert("BARE")
    await _insert("THEIRS", value="x", owner="bob")
    yield
    await execute_store_sql("DELETE FROM variables")


def _to_bob(name: str) -> OwnerRewrite:
    return OwnerRewrite(name=name, owner="bob", transferred_by="root", transferred_at=datetime.now(UTC))


async def test_a_secret_s_sealed_value_stands_beside_its_record_alone() -> None:
    stored = await read_variables(["TOKEN", "REGION", "ABSENT"])

    assert sorted(stored) == ["REGION", "TOKEN"]
    assert (stored["TOKEN"].record.value, stored["TOKEN"].sealed_value) == (None, b"sealed")
    assert (stored["REGION"].record.value, stored["REGION"].sealed_value) == ("north", None)
    assert "sealed" not in repr(stored["TOKEN"])
    assert [variable.name for variable in await list_variables()] == ["BARE", "REGION", "THEIRS", "TOKEN"]


async def test_every_variable_is_read_with_its_sealed_value_in_name_order() -> None:
    names = ["BARE", "REGION", "THEIRS", "TOKEN"]
    stored = await read_variables(names)

    assert await read_every_variable() == [stored[name] for name in names]


@pytest.mark.parametrize(("secret", "value", "sealed"), [(True, "x", None), (False, None, None), (False, "x", b"x")])
async def test_a_row_of_both_kinds_or_neither_is_refused(secret: bool, value: str | None, sealed: bytes | None) -> None:
    with pytest.raises(CheckViolation):
        await execute_store_sql(
            "INSERT INTO variables (name, secret, value, sealed_value, ownership) VALUES ('MIXED', %s, %s, %s, '{}')",
            (secret, value, sealed),
        )


async def test_a_change_of_owner_empties_a_secret_s_value_and_leaves_a_plain_one() -> None:
    registration = variable_registration()
    for name in ("TOKEN", "REGION"):
        await registration.rewrite_owner(_to_bob(name), await stored_variable(name))

    stored = await read_variables(["TOKEN", "REGION"])
    assert {name: one.record.owner for name, one in stored.items()} == {"TOKEN": "bob", "REGION": "bob"}
    assert stored["TOKEN"].record.transferred_by == "root"
    assert stored["TOKEN"].sealed_value is None
    assert stored["REGION"].record.value == "north"


async def test_a_share_and_a_disable_keep_a_secret_s_value() -> None:
    registration = variable_registration()
    assert registration.write_sharing is not None

    await registration.write_sharing("TOKEN", await stored_variable("TOKEN"), "*")
    await registration.write_enabled("TOKEN", await stored_variable("TOKEN"), False)

    stored = (await read_variables(["TOKEN"]))["TOKEN"]
    assert (stored.record.shared_with, stored.record.enabled, stored.sealed_value) == ("*", False, b"sealed")


async def test_an_ended_owner_s_variables_go_and_another_s_stays() -> None:
    gone = await stored_variable("TOKEN")
    remove = variable_registration().remove_with_owner
    assert remove is not None

    assert await remove("alice", ["TOKEN", "ABSENT", "THEIRS"]) == ["TOKEN", "ABSENT"]

    assert [variable.name for variable in await list_variables()] == ["BARE", "REGION", "THEIRS"]
    with pytest.raises(RecordOutOfReachError):
        await variable_registration().write_enabled("TOKEN", gone, False)


async def test_the_sealed_values_are_listed_and_one_is_rewritten_only_as_read() -> None:
    assert await list_sealed_values() == [SealedValue("BARE", None), SealedValue("TOKEN", b"sealed")]

    assert await rewrite_sealed_value("TOKEN", b"again", expected=b"stale") is False
    assert await rewrite_sealed_value("TOKEN", b"again", expected=b"sealed") is True
    assert await rewrite_sealed_value("BARE", b"again", expected=b"sealed") is False

    assert await list_sealed_values() == [SealedValue("BARE", None), SealedValue("TOKEN", b"again")]


def _stored(name: str, value: str | None, sealed: bytes | None = None, owner: str = "alice") -> StoredVariable:
    at = datetime(2030, 1, 1, tzinfo=UTC)
    record = Variable(name=name, value=value, secret=value is None, owner=owner, created_at=at, updated_at=at)
    return StoredVariable(record, sealed)


async def test_a_new_variable_is_written_whole_and_a_taken_name_writes_nothing() -> None:
    plain, secret = _stored("PLAIN", " two\nlines "), _stored("SECRET", None, b"sealed")

    assert [await create_variable(each) for each in (plain, secret, _stored("REGION", "x", owner="bob"))] == [
        True,
        True,
        False,
    ]

    assert await read_variables(["PLAIN", "SECRET"]) == {"PLAIN": plain, "SECRET": secret}
    region = (await read_variables(["REGION"]))["REGION"].record
    assert (region.owner, region.value) == ("alice", "north")


async def test_a_replaced_value_leaves_whose_the_variable_is() -> None:
    before = (await read_variables(["BARE"]))["BARE"].record
    given = _stored("BARE", None, b"again", owner="bob")

    assert await write_variable_value(given) is True
    assert await write_variable_value(_stored("ABSENT", "x")) is False

    after = (await read_variables(["BARE"]))["BARE"]
    assert after.sealed_value == b"again"
    assert after.record == before.model_copy(update={"updated_at": given.record.updated_at})


async def test_a_deleted_variable_stands_no_more() -> None:
    assert await delete_variable("REGION") is True
    assert await delete_variable("REGION") is False
    assert await read_variables(["REGION"]) == {}


async def test_a_restore_writes_the_owner_and_the_sealed_value_as_given() -> None:
    kept = await read_variables(["TOKEN"])
    given = [_stored("TOKEN", None, b"theirs", owner="bob"), _stored("REGION", None, b"now"), _stored("NEW", "x")]

    assert await restore_variables(given, overwrite=False) == ["skipped_existing", "skipped_existing", "created"]
    assert await read_variables(["TOKEN"]) == kept

    assert await restore_variables(given, overwrite=True) == ["updated", "updated", "updated"]
    assert await read_variables(["TOKEN", "REGION", "NEW"]) == {each.record.name: each for each in given}


async def test_an_archived_plain_row_with_a_sealed_value_is_refused_and_the_rest_are_restored() -> None:
    exported = {row["name"]: row for row in await export_variables()}
    await execute_store_sql("DELETE FROM variables")

    mixed = {**exported["REGION"], "sealed_value_b64": exported["TOKEN"]["sealed_value_b64"]}
    report = await import_variables([mixed, exported["TOKEN"], exported["THEIRS"]])

    assert (report.created, report.skipped, len(report.errors)) == (2, 1, 1)
    assert report.errors[0].startswith("variable 'REGION': ")
    assert sorted(await read_variables(["REGION", "TOKEN", "THEIRS"])) == ["THEIRS", "TOKEN"]
