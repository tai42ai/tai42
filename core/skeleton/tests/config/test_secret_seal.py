"""The check that keeps a secret out of plain text: what keeps its marker, and what is refused."""

from __future__ import annotations

import copy
from typing import Any, cast

import pytest
from tai42_kit.utils.data import dump_manifest, load_manifest, parse_manifest_expanded

from tai42_skeleton.config.secret_seal import MarkedDocument, ResolvedSecretError, seal_resolved_secrets

_ENV = {
    "TOKEN": "tok-9f3a",
    "KEY": "k-77",
    "PORT": "5432",
    "REGION": "north",
    "PIN": "8812",
    "RATIO": "0.25",
    "FLAG": "true",
    "TAI_ENV_SECRET_KEYS": "KEY,PIN,RATIO,UNSET",
}

_INT = "tag:yaml.org,2002:int"
_BOOL = "tag:yaml.org,2002:bool"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)


def _marked(document: Any) -> MarkedDocument:
    return MarkedDocument(document, parse_manifest_expanded(dump_manifest(cast("Any", document))))


def _resolved(document: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(_marked(document).expanded)


def _sealed(document: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    seal_resolved_secrets(document, _marked(copy.deepcopy(stored)), _ENV)
    return document


def _refusal(document: dict[str, Any], stored: dict[str, Any]) -> str:
    with pytest.raises(ResolvedSecretError) as caught:
        _sealed(document, stored)
    text = str(caught.value)
    assert not [value for name, value in _ENV.items() if name != "TAI_ENV_SECRET_KEYS" and value in text]
    return text


def _refused_at(place: str, variable: str) -> str:
    return f"{place} would store in plain text the value of {variable}; write the variable there as an !ENV marker"


_STORED: dict[str, Any] = {
    "mcp": [
        {
            "title": "one",
            "config": {
                "url": "!ENV http://${KEY}@host",
                "args": ["--token", "!ENV ${TOKEN}", "!ENV --region=${REGION}", "north"],
                "port": f"!ENV {_INT} ${{PORT}}",
                "on": "!ENV ${TOKEN}",
            },
        },
        {"title": "two", "config": {"steps": [{"label": "!ENV ${REGION}", "word": "tok-9f3a"}]}},
    ]
}


def test_a_resolved_round_trip_gets_every_marker_back() -> None:
    stored = copy.deepcopy(_STORED)
    # A YAML 1.1 reader takes this key for a yes, so the resolved view does not hold it as written.
    del stored["mcp"][0]["config"]["on"]

    assert _sealed(_resolved(stored), stored) == stored


def test_a_document_that_keeps_its_markers_is_left_as_it_is() -> None:
    assert _sealed(copy.deepcopy(_STORED), _STORED) == _STORED


def test_the_views_of_a_document_read_from_a_file_are_sealed_alike() -> None:
    stored = load_manifest("mcp:\n- title: one\n  config:\n    url: !ENV http://${KEY}@host\n    on: !ENV ${TOKEN}\n")

    assert _sealed(copy.deepcopy(cast("Any", stored)), cast("Any", stored)) == stored


def test_another_change_does_not_search_what_nobody_changed() -> None:
    document = copy.deepcopy(_STORED)
    document["mcp"].append({"title": "three", "config": {"url": "http://plain"}})

    assert _sealed(document, _STORED)["mcp"][:2] == _STORED["mcp"]


def test_elements_moved_added_and_dropped_keep_their_own_markers() -> None:
    stored = {"args": ["a", "!ENV ${TOKEN}", {"name": "x", "v": "!ENV ${KEY}"}, {"name": "y", "v": "!ENV ${KEY}"}]}
    document = {"args": [{"name": "y", "v": "k-77"}, "new", {"name": "x", "v": "k-77", "w": 1}, "tok-9f3a"]}

    assert _sealed(document, stored) == {
        "args": [{"name": "y", "v": "!ENV ${KEY}"}, "new", {"name": "x", "v": "!ENV ${KEY}", "w": 1}, "!ENV ${TOKEN}"]
    }


def test_an_edited_element_with_no_identity_keeps_the_marker_beside_the_edit() -> None:
    stored = {"steps": [{"label": "!ENV ${TOKEN}", "n": 1}]}

    assert _sealed({"steps": [{"label": "tok-9f3a", "n": 2}]}, stored) == {
        "steps": [{"label": "!ENV ${TOKEN}", "n": 2}]
    }


def test_an_element_named_by_a_marker_is_known_by_it() -> None:
    stored = {"steps": [{"name": "!ENV ${REGION}", "word": "tok-9f3a", "n": 1}], "other": "!ENV ${TOKEN}"}
    document = copy.deepcopy(stored)
    document["steps"][0]["n"] = 2

    assert _sealed(document, stored)["steps"] == [{"name": "!ENV ${REGION}", "word": "tok-9f3a", "n": 2}]


@pytest.mark.parametrize(
    ("stored", "document", "place", "variable"),
    [
        # A whole text a marker resolves to, whatever its variable, digits among them.
        ({"a": "!ENV ${TOKEN}"}, {"b": "tok-9f3a"}, "b", "TOKEN"),
        ({"a": "!ENV ${REGION}"}, {"a": "!ENV ${REGION}", "b": ["x", {"c": "north"}]}, "b[1].c", "REGION"),
        ({"a": "!ENV ${PORT}"}, {"a": "!ENV ${PORT}", "b": "5432"}, "b", "PORT"),
        ({"a": "!ENV Bearer ${TOKEN}"}, {"b": "Bearer tok-9f3a"}, "b", "TOKEN"),
        # A value its own marker placed inside a longer text, still there after an edit.
        ({"a": "!ENV http://${TOKEN}@old"}, {"a": "http://tok-9f3a@new"}, "a", "TOKEN"),
        ({"a": ["!ENV --t=${TOKEN}", "x"]}, {"a": ["y", "--t=tok-9f3a --v", "x"]}, "a[1]", "TOKEN"),
        ({"a": "!ENV http://${TOKEN}@old"}, {"a": {"url": "http://tok-9f3a@new"}}, "a.url", "TOKEN"),
        # A variable marked secret, inside any text.
        ({"a": 1}, {"a": 1, "b": "http://k-77@host"}, "b", "KEY"),
        # The number of one, as a number or as its digits.
        ({"a": f"!ENV {_INT} ${{PIN}}"}, {"b": 8812}, "b", "PIN"),
        ({"a": 1}, {"a": 8812}, "a", "PIN"),
        ({"a": 1}, {"a": "8812"}, "a", "PIN"),
        ({"a": 1}, {"a": "08812"}, "a", "PIN"),
        ({"a": 1}, {"a": 0.25}, "a", "RATIO"),
        ({"a": 1}, {"a": ".25"}, "a", "RATIO"),
    ],
)
def test_a_secret_in_what_was_changed_is_refused_naming_its_place(
    stored: dict[str, Any], document: dict[str, Any], place: str, variable: str
) -> None:
    assert _refusal(document, stored) == _refused_at(place, variable)


@pytest.mark.parametrize(
    ("stored", "added"),
    [
        # Another variable's value inside a longer text, and its number or its yes or no.
        ({"a": "!ENV ${REGION}"}, "northern"),
        ({"a": "!ENV http://${TOKEN}@old"}, "see tok-9f3a"),
        ({"a": f"!ENV {_INT} ${{PORT}}"}, 5432),
        ({"a": f"!ENV {_BOOL} ${{FLAG}}"}, True),
        # A marker's own text: its names and its defaults.
        ({"a": "!ENV ${TOKEN}"}, "!ENV ${OTHER:tok-9f3a}"),
        ({"a": "!ENV ${TOKEN}"}, "!ENV ${KEY:k-77}"),
        # A longer number, and a text that only holds digits like it.
        ({"a": 1}, 88120),
        ({"a": 1}, None),
    ],
)
def test_nothing_else_is_refused(stored: dict[str, Any], added: Any) -> None:
    assert _sealed({**copy.deepcopy(stored), "b": added}, stored) == {**stored, "b": added}


def test_a_value_changed_to_a_plain_one_keeps_it() -> None:
    assert _sealed({"a": "http://plain"}, {"a": "!ENV http://${TOKEN}@old"}) == {"a": "http://plain"}


def test_a_yes_is_not_the_number_one() -> None:
    assert _sealed({"a": 1}, {"a": f"!ENV {_BOOL} ${{FLAG}}"}) == {"a": 1}


def test_a_marker_s_text_of_a_document_beside_it_is_refused_too() -> None:
    beside = [_marked({"x": "!ENV ${TOKEN}"})]

    with pytest.raises(ResolvedSecretError) as caught:
        seal_resolved_secrets({"b": "tok-9f3a"}, _marked({"a": 1}), _ENV, beside=beside)

    assert str(caught.value) == _refused_at("b", "TOKEN")
