"""A renamed call keeps its program's meaning; only real calls are renamed."""

import pytest

from tai42_kit.states.jq_call_rename import rename_calls
from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError


@pytest.mark.parametrize(
    ("program", "renamed"),
    [
        pytest.param("old({a: 1}) + 1", "new({a: 1}) + 1", id="call"),
        pytest.param('"n: \\(old(1))"', '"n: \\(new(1))"', id="interpolation"),
        pytest.param('"old(1)"', '"old(1)"', id="string"),
        pytest.param(".old + older(1)", ".old + older(1)", id="field-and-longer-name"),
        pytest.param("1 # old(1)", "1 ", id="comment"),
        pytest.param("old({a: 1})\n  + 1", "new({a: 1})\n  + 1", id="lines"),
        pytest.param("# note\n\n  old(1)", "\n\n  new(1)", id="before-the-first-token"),
    ],
)
def test_only_a_call_is_renamed(program: str, renamed: str) -> None:
    assert rename_calls(program, {"old": "new"}) == renamed


def test_a_text_that_cannot_be_tokenized_is_refused() -> None:
    with pytest.raises(UnboundedProgramError):
        rename_calls('"open', {})
