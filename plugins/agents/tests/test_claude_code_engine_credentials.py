"""What a ``credentials`` frame placed: the files as the environment, the secrets recorded, what makes two differ."""

from __future__ import annotations

import stat
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

import pytest

from tai42_agents.claude_code.engine.codec import ProtocolFault, write_down_frame
from tai42_agents.claude_code.engine.credentials import Placement, read_placement
from tai42_agents.claude_code.engine.protocol import ConnectionSignin, CredentialsFrame, SettingSignin

KEY_VARIABLE = "GOOGLE_APPLICATION_CREDENTIALS"
KEY = '{\r\n  "private_key": "line one\\nline two"\r\n}\n'
SIGNIN = ConnectionSignin(way="vertex_service_account", label="Google service account")


@pytest.fixture
def engine_home(tmp_path: Path) -> Path:
    """An engine home whose sign-in has a switch, a region and a key file."""
    home = tmp_path / ".tai42"
    _write(home, "CLAUDE_CODE_USE_VERTEX", "1")
    _write(home, "CLOUD_ML_REGION", "a-region")
    _write(home, KEY_VARIABLE, str(home / "creds" / "key-files" / KEY_VARIABLE))
    _write(home, f"key-files/{KEY_VARIABLE}", KEY)
    return home


def _write(home: Path, name: str, value: str) -> None:
    path = home / "creds" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value.encode())


def _frame(*secret: str) -> CredentialsFrame:
    return CredentialsFrame(id="c-1", signin=SIGNIN, secret=list(secret), options={"model": "a-model"})


def _read(home: Path) -> Placement:
    return read_placement(home, _frame(), record_secrets=None)


def test_the_environment_is_every_variable_file_and_no_key_file(engine_home: Path) -> None:
    placement = _read(engine_home)
    assert placement.environment == {
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLOUD_ML_REGION": "a-region",
        KEY_VARIABLE: str(engine_home / "creds" / "key-files" / KEY_VARIABLE),
    }
    assert placement.signin == SIGNIN
    assert placement.options == {"model": "a-model"}


def test_a_folder_beside_the_variables_is_none_of_them(engine_home: Path) -> None:
    expected = _read(engine_home).environment
    _write(engine_home, ".replacing.Ab12Cd/A_TOKEN", "half a value")
    assert _read(engine_home).environment == expected


def test_a_variable_named_files_is_a_variable_beside_the_key_files(engine_home: Path) -> None:
    _write(engine_home, "files", "a-value")
    placement = _read(engine_home)
    assert placement.environment["files"] == "a-value"
    assert placement.keys == {KEY_VARIABLE: KEY}


def test_a_value_keeps_its_line_ends(engine_home: Path) -> None:
    _write(engine_home, "A_TOKEN", "one\r\ntwo\n")
    assert _read(engine_home).environment["A_TOKEN"] == "one\r\ntwo\n"


def test_a_home_with_no_credential_directory_places_nothing(tmp_path: Path) -> None:
    assert _read(tmp_path).environment == {}


def test_a_file_that_is_no_text_raises(engine_home: Path) -> None:
    (engine_home / "creds" / "A_TOKEN").write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        _read(engine_home)


# --- The secrets recorded -------------------------------------------------------------------


def test_a_secret_is_recorded_a_key_by_its_content_and_no_other_file(engine_home: Path) -> None:
    _write(engine_home, "A_TOKEN", "a-secret")
    recorded: list[Mapping[str, str]] = []
    read_placement(engine_home, _frame("A_TOKEN", KEY_VARIABLE), record_secrets=recorded.append)
    assert recorded == [{"A_TOKEN": "a-secret", KEY_VARIABLE: KEY}]


@pytest.mark.parametrize("is_recording", [True, False])
def test_a_secret_with_no_file_is_a_fault_and_nothing_is_recorded(engine_home: Path, is_recording: bool) -> None:
    recorded: list[Mapping[str, str]] = []
    frame = _frame(KEY_VARIABLE, "ABSENT_ONE", "ABSENT_TWO")
    with pytest.raises(ProtocolFault) as raised:
        read_placement(engine_home, frame, record_secrets=recorded.append if is_recording else None)
    fault = "the credentials frame names secrets that have no file: ABSENT_ONE, ABSENT_TWO"
    assert str(raised.value) == str(ProtocolFault(fault, write_down_frame(frame)))
    assert recorded == []


def test_with_the_redaction_off_reading_a_secret_writes_nothing(engine_home: Path) -> None:
    before = sorted(engine_home.rglob("*"))
    placement = read_placement(engine_home, _frame(KEY_VARIABLE), record_secrets=None)
    assert placement.keys == {KEY_VARIABLE: KEY}
    assert sorted(engine_home.rglob("*")) == before


def test_a_record_that_fails_raises_so_nothing_starts_on_the_values(engine_home: Path) -> None:
    def fail(secrets: Mapping[str, str]) -> NoReturn:
        raise OSError("no space left")

    with pytest.raises(OSError, match=r"^no space left$"):
        read_placement(engine_home, _frame(KEY_VARIABLE), record_secrets=fail)


# --- Two placements compared ----------------------------------------------------------------


def test_the_same_files_written_again_are_equal_whatever_the_secrets_named(engine_home: Path) -> None:
    first = _read(engine_home)
    _write(engine_home, "CLOUD_ML_REGION", "a-region")
    (engine_home / "creds" / "CLOUD_ML_REGION").chmod(stat.S_IRUSR)
    assert read_placement(engine_home, _frame(KEY_VARIABLE), record_secrets=None) == first


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("A_TOKEN", "added"),
        ("CLOUD_ML_REGION", "another"),
        (f"key-files/{KEY_VARIABLE}", "another key, the path the same"),
    ],
)
def test_a_file_added_or_with_another_content_differs(engine_home: Path, name: str, value: str) -> None:
    first = _read(engine_home)
    _write(engine_home, name, value)
    assert _read(engine_home) != first


def test_a_file_removed_differs(engine_home: Path) -> None:
    first = _read(engine_home)
    (engine_home / "creds" / "CLOUD_ML_REGION").unlink()
    assert _read(engine_home) != first


def test_another_signin_or_option_differs(engine_home: Path) -> None:
    first = _read(engine_home)
    assert replace(first, signin=SettingSignin(setting="A_SETTING")) != first
    assert replace(first, options={"model": "another"}) != first


def test_only_a_connection_made_the_login_way_runs_on_the_login(engine_home: Path) -> None:
    placement = _read(engine_home)
    login = ConnectionSignin(way="login", label="Claude sign-in")
    assert replace(placement, signin=login).runs_on_login
    assert not placement.runs_on_login
    assert not replace(placement, signin=SettingSignin(setting="login")).runs_on_login
