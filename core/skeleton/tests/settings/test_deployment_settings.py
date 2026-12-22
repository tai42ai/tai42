"""The deployment a unit test starts as: no database configured and no env file read, whatever the host names."""

from __future__ import annotations

import contextvars
import os
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from tai42_kit.db import component_binding_declared, database_configured
from tai42_kit.settings import DEFAULT_ENV_FILE, TaiBaseSettings, reset_all_settings
from tai42_kit.time_testing import poll_until_blocking

from .._deployment_settings import (
    deploy_with_no_database_and_no_env_file,
    shut_out_host_database_and_env_file,
    turn_env_file_reading_on,
)
from .._env_gated_tiers import real_pg_given
from ..conftest import pytest_runtest_setup, pytest_runtest_teardown

if TYPE_CHECKING:
    from pathlib import Path

# The database configuration read with both doors naming the database, and with neither naming it.
_NAMED = (True, "other", True, "other")
_UNNAMED = (False, None, False, None)


def _database_variables() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name.startswith(("TAI_DATABASE_", "TAI_DB_BINDING_"))}


# Read while this module is collected.
_AT_COLLECTION = (TaiBaseSettings.tai_env_file, _database_variables())


def _database_configuration() -> tuple[bool, str | None, bool, str | None]:
    reset_all_settings()
    return (
        database_configured("default"),
        component_binding_declared("sessions"),
        database_configured("other"),
        component_binding_declared("states"),
    )


def _read_in_a_thread() -> tuple[bool, str | None, bool, str | None]:
    read: list[tuple[bool, str | None, bool, str | None]] = []
    thread = threading.Thread(target=lambda: read.append(_database_configuration()))
    thread.start()
    poll_until_blocking(lambda: not thread.is_alive())
    return read[0]


def _read_everywhere() -> list[tuple[bool, str | None, bool, str | None]]:
    return [_database_configuration(), contextvars.Context().run(_database_configuration), _read_in_a_thread()]


def test_a_deployment_with_no_database_and_no_env_file_reads_neither_door_in_any_context_or_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / DEFAULT_ENV_FILE).write_text("TAI_DATABASE_OTHER_PG_PASSWORD=dotenv\nTAI_DB_BINDING_STATES=other\n")
    turn_env_file_reading_on(monkeypatch)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "host")
    monkeypatch.setenv("TAI_DB_BINDING_SESSIONS", "other")
    assert _read_everywhere() == [_NAMED] * 3

    deploy_with_no_database_and_no_env_file(monkeypatch)

    assert _read_everywhere() == [_UNNAMED] * 3


def test_shutting_out_the_host_database_and_env_file_restores_the_process_exactly_on_every_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "host")
    monkeypatch.setenv("TAI_DB_BINDING_SESSIONS", "other")
    turn_env_file_reading_on(monkeypatch)
    before = (TaiBaseSettings.tai_env_file, _database_variables())
    shut_out = before if real_pg_given() else (None, {})

    with shut_out_host_database_and_env_file():
        assert (TaiBaseSettings.tai_env_file, _database_variables()) == shut_out
    assert (TaiBaseSettings.tai_env_file, _database_variables()) == before

    with pytest.raises(RuntimeError), shut_out_host_database_and_env_file():
        raise RuntimeError
    assert (TaiBaseSettings.tai_env_file, _database_variables()) == before


def test_a_tests_teardown_restores_the_deployment_its_setup_shut_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "host")
    turn_env_file_reading_on(monkeypatch)
    before = (TaiBaseSettings.tai_env_file, _database_variables())
    item = cast(Any, SimpleNamespace(stash=pytest.Stash()))

    pytest_runtest_setup(item)
    during = (TaiBaseSettings.tai_env_file, _database_variables())
    teardown = pytest_runtest_teardown(item)
    next(teardown)
    with pytest.raises(StopIteration):
        next(teardown)

    assert during == (before if real_pg_given() else (None, {}))
    assert (TaiBaseSettings.tai_env_file, _database_variables()) == before


def test_a_skeleton_test_module_is_collected_with_no_host_database_variable_and_no_env_file() -> None:
    assert (_AT_COLLECTION == (None, {})) is not real_pg_given()


def test_a_unit_test_starts_with_no_host_database_variable_and_no_env_file() -> None:
    database_env = _database_variables()
    assert (TaiBaseSettings.tai_env_file is None) is not real_pg_given()
    if not real_pg_given():
        # The one variable is the suite's own non-dialable host, set by a fixture after the seam.
        assert database_env == {"TAI_DATABASE_DEFAULT_PG_HOST": "offline.invalid"}
