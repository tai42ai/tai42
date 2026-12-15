"""A host-process compute's session facts: written once, readable by the provider's user alone, read back whole."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox import SessionFacts, read_session_facts, write_session_facts
from tai42_kit.sandbox.host_session_facts import FACTS_NAME

_FACTS = SessionFacts(
    workspace_path="/ws",
    env={"CREDENTIAL": SecretStr("top-secret")},
    fields={"home_path": "/ws-home", "image": None, "parts": [1, "two"]},
)


def test_facts_are_read_back_as_written_by_the_provider_s_user_alone(tmp_path: Path) -> None:
    write_session_facts(tmp_path, _FACTS)
    read = read_session_facts(tmp_path)
    assert (read.workspace_path, read.fields) == (_FACTS.workspace_path, _FACTS.fields)
    assert {name: value.get_secret_value() for name, value in read.env.items()} == {"CREDENTIAL": "top-secret"}
    assert stat.S_IMODE((tmp_path / FACTS_NAME).stat().st_mode) == 0o600


def test_facts_with_no_provider_fields_read_back_with_no_fields(tmp_path: Path) -> None:
    write_session_facts(tmp_path, SessionFacts(workspace_path="/ws", env={}))
    assert read_session_facts(tmp_path) == SessionFacts(workspace_path="/ws", env={}, fields={})


def test_facts_already_written_are_not_written_over(tmp_path: Path) -> None:
    write_session_facts(tmp_path, _FACTS)
    with pytest.raises(SandboxError, match="cannot be written"):
        write_session_facts(tmp_path, SessionFacts(workspace_path="/other", env={}))
    assert read_session_facts(tmp_path).workspace_path == "/ws"


def test_facts_of_a_compute_gone_are_its_absence(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match=rf"^the compute {tmp_path / 'gone'} is gone$"):
        read_session_facts(tmp_path / "gone")


def test_facts_the_host_refuses_to_write_or_read_are_a_failure_naming_the_file_and_no_value(tmp_path: Path) -> None:
    path = tmp_path / FACTS_NAME
    path.mkdir()
    with pytest.raises(SandboxError, match="cannot be written") as unwritten:
        write_session_facts(tmp_path, _FACTS)
    with pytest.raises(SandboxError, match="cannot be read") as unread:
        read_session_facts(tmp_path)
    for failure in (unwritten.value, unread.value):
        assert str(path) in str(failure)
        assert "top-secret" not in str(failure)


@pytest.mark.parametrize(
    "text",
    [
        '{"workspace_path": "/ws", "env": {"CREDENTIAL": "top-sec',
        '{"env": {"CREDENTIAL": "top-secret"}, "fields": {}}',
        '{"workspace_path": 1, "env": {"CREDENTIAL": "top-secret", "N": 5}, "fields": 3}',
        '{"workspace_path": "/ws", "env": {}, "fields": {}, "CREDENTIAL": "top-secret"}',
        '["top-secret"]',
    ],
    ids=["cut", "a field missing", "fields of the wrong type", "an unknown field", "no object"],
)
def test_a_file_that_holds_no_session_facts_is_a_failure_naming_the_file_and_no_value(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / FACTS_NAME
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SandboxError, match="holds no session facts") as refused:
        read_session_facts(tmp_path)
    assert str(path) in str(refused.value)
    assert refused.value.__cause__ is None
    assert "top-sec" not in str(refused.value)
