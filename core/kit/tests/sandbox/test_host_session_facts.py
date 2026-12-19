"""A host-process compute's session facts: written once, readable by the provider's user alone, read back whole."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox import SessionFacts, read_session_facts, write_session_facts
from tai42_kit.sandbox.host_session_facts import FACTS_NAME

_FACTS = SessionFacts(
    workspace_path="/ws",
    fields={"home_path": "/ws-home", "image": None, "parts": [1, "two"]},
)


def test_facts_are_read_back_as_written_by_the_provider_s_user_alone(tmp_path: Path) -> None:
    write_session_facts(tmp_path, _FACTS)
    read = read_session_facts(tmp_path)
    assert (read.workspace_path, read.fields) == (_FACTS.workspace_path, _FACTS.fields)
    assert stat.S_IMODE((tmp_path / FACTS_NAME).stat().st_mode) == 0o600


def test_facts_with_no_provider_fields_read_back_with_no_fields(tmp_path: Path) -> None:
    write_session_facts(tmp_path, SessionFacts(workspace_path="/ws"))
    assert read_session_facts(tmp_path) == SessionFacts(workspace_path="/ws", fields={})


def test_facts_already_written_are_not_written_over(tmp_path: Path) -> None:
    write_session_facts(tmp_path, _FACTS)
    with pytest.raises(SandboxError, match="cannot be written"):
        write_session_facts(tmp_path, SessionFacts(workspace_path="/other"))
    assert read_session_facts(tmp_path).workspace_path == "/ws"


def test_facts_of_a_compute_gone_are_its_absence(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match=rf"^the compute {tmp_path / 'gone'} is gone$"):
        read_session_facts(tmp_path / "gone")


def test_facts_the_host_refuses_to_write_or_read_are_a_failure_naming_the_file(tmp_path: Path) -> None:
    path = tmp_path / FACTS_NAME
    path.mkdir()
    with pytest.raises(SandboxError, match="cannot be written") as unwritten:
        write_session_facts(tmp_path, _FACTS)
    with pytest.raises(SandboxError, match="cannot be read") as unread:
        read_session_facts(tmp_path)
    for failure in (unwritten.value, unread.value):
        assert str(path) in str(failure)


@pytest.mark.parametrize(
    ("text", "refusal"),
    [
        ('{"workspace_path": "/ws", "fields": {"home_pa', "Invalid JSON: "),
        ('{"fields": {}}', "workspace_path: Field required"),
        (
            '{"workspace_path": 1, "fields": 3}',
            "workspace_path: Input should be a valid string; fields: Input should be an object",
        ),
        ('{"workspace_path": "/ws", "fields": {}, "secret_path": "/ws-home"}', "Extra inputs are not permitted"),
        ('["/ws"]', "Input should be an object"),
    ],
    ids=["cut", "a field missing", "fields of the wrong type", "an unknown field", "no object"],
)
def test_a_file_that_holds_no_session_facts_is_a_failure_naming_the_file_and_each_declared_field(
    tmp_path: Path, text: str, refusal: str
) -> None:
    path = tmp_path / FACTS_NAME
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SandboxError) as refused:
        read_session_facts(tmp_path)
    assert str(refused.value).startswith(f"{path} holds no session facts: {refusal}")
    assert "secret" not in str(refused.value)
