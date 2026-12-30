"""A document's ``!ENV`` markers resolved against an env that is handed in."""

from __future__ import annotations

import pytest

from tai42_kit.utils.data.env_marker_resolution import resolve_markers

_ENV = {"P": "5432", "F": "true", "EMPTY": "", "REF": "${P}", "TEXT": "a: b"}


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("!ENV ${P}", "5432"),
        ("!ENV tag:yaml.org,2002:int ${P}", 5432),
        ("!ENV tag:yaml.org,2002:bool ${F}", True),
        ("!ENV tag:yaml.org,2002:int ${ABSENT:7}", 7),
        ("!ENV x-${P}-${F}", "x-5432-true"),
        ("!ENV ${P}${P}", "54325432"),
        ("!ENV ${ABSENT}", "N/A"),
        ("!ENV ${ABSENT:}", ""),
        ("!ENV ${P:}", "5432"),
        ("!ENV x-${ABSENT:}-${P:}", "x--5432"),
        ("!ENV ${ABSENT:http://h:1/p}", "http://h:1/p"),
        ("!ENV ${EMPTY:other}", ""),
        ("!ENV ${REF}/${P}", "5432/5432"),
        ("!ENV ${TEXT}", "a: b"),
        ("!ENV plain", "plain"),
        ("${P}", "${P}"),
        ("[1, 1.5, true, null, !ENV '${P}', {c: !ENV '${F}'}]", [1, 1.5, True, None, "5432", {"c": "true"}]),
        ("!ENV |\n  first ${P}\n  second ${F}\n", "first 5432\nsecond true\n"),
    ],
)
def test_a_marker_resolves_to_its_variables_values(text: str, value: object) -> None:
    assert resolve_markers(f"a: {text}", _ENV) == {"a": value}


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('"!ENV ${P}"', "5432"),
        ("'!ENV x-${ABSENT:}-${P}'", "x--5432"),
        ('"!ENV tag:yaml.org,2002:int ${P}"', 5432),
        ("|-\n  !ENV ${P}", "5432"),
        ('"a !ENV ${P}"', "a !ENV ${P}"),
    ],
)
def test_a_marker_written_as_text_resolves_as_the_tag_does(text: str, value: object) -> None:
    assert resolve_markers(f"a: {text}", _ENV) == {"a": value}


@pytest.mark.parametrize("text", ["!ENV ${M}", '"!ENV ${M}"', "!ENV tag:yaml.org,2002:str ${M}"])
def test_a_value_that_reads_as_a_marker_is_not_resolved_again(text: str) -> None:
    assert resolve_markers(f"a: {text}", {"M": "!ENV ${P}", "P": "5432"}) == {"a": "!ENV ${P}"}


def test_an_empty_document_holds_nothing() -> None:
    assert resolve_markers("", _ENV) is None


def test_a_marker_reads_the_env_it_is_handed_and_not_the_process_s(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("P", "process")

    assert resolve_markers("a: !ENV ${P}", {"P": "judged"}) == {"a": "judged"}
    assert resolve_markers("a: !ENV ${P}", {}) == {"a": "N/A"}
