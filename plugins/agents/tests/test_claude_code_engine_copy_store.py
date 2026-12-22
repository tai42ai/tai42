"""The store of a conversation's copy: the copy read in pieces."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.copy_store import projects_path, read_copy

CONTENT = bytes(range(256))


@pytest.fixture
def engine_home(tmp_path: Path) -> Path:
    """A home whose store holds one copy."""
    project = projects_path(tmp_path) / "-workspace"
    project.mkdir(parents=True)
    (project / "a-copy.jsonl").write_bytes(CONTENT)
    return tmp_path


def read(engine_home: Path, offset: int, length: int, copy_id: str = "a-copy") -> bytes:
    piece = read_copy(engine_home=engine_home, copy_id=copy_id, offset=offset, length=length)
    return base64.b64decode(piece, validate=True)


def test_the_pieces_together_are_the_copy(engine_home: Path) -> None:
    pieces = [read(engine_home, offset, 100) for offset in (0, 100, 200)]
    assert [len(piece) for piece in pieces] == [100, 100, 56]
    assert b"".join(pieces) == CONTENT


def test_a_piece_past_the_copys_end_is_empty(engine_home: Path) -> None:
    assert read(engine_home, len(CONTENT), 100) == b""


def test_a_piece_of_a_copy_that_is_not_there_fails(engine_home: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read(engine_home, 0, 100, copy_id="another")


def test_a_piece_where_no_store_stands_fails(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read(tmp_path, 0, 100)
