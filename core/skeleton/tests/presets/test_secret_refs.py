"""Resolving ``!ENV ${VAR}`` secret references in a preset's ``fixed_kwargs``.

``resolve_secret_refs`` materialises each reference: a present variable resolves to a
masked ``SecretValue``; an absent variable with a ``:default`` resolves to that default
in the clear; an absent required variable — or a marker that is not a single
``${VAR[:default]}`` reference — raises loudly naming the variable and the leaf.
Non-marker leaves and non-string values pass through untouched, and the input is never
mutated.
"""

from __future__ import annotations

import pytest
from tai42_contract.secrets import SecretValue

from tai42_skeleton.presets.secret_refs import (
    ReferencedSecret,
    put_back_secrets,
    resolve_secret_refs,
    take_out_secrets,
)


def test_present_var_resolves_to_a_masked_secret_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRESET_TOKEN", "s3cr3t")
    resolved = resolve_secret_refs({"token": "!ENV ${PRESET_TOKEN}"})
    secret = resolved["token"]
    assert isinstance(secret, SecretValue)
    assert secret.reveal() == "s3cr3t"


def test_absent_required_var_raises_naming_var_and_pointer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRESET_MISSING", raising=False)
    with pytest.raises(ValueError, match=r"PRESET_MISSING") as exc:
        resolve_secret_refs({"token": "!ENV ${PRESET_MISSING}"})
    assert "/token" in str(exc.value)


def test_absent_var_with_default_resolves_to_the_default_in_the_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRESET_REGION", raising=False)
    resolved = resolve_secret_refs({"region": "!ENV ${PRESET_REGION:eu-west}"})
    # A default is opt-in non-secret config: stored/baked in the clear, never wrapped.
    assert resolved["region"] == "eu-west"
    assert not isinstance(resolved["region"], SecretValue)


def test_present_var_wins_over_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRESET_REGION", "us-east")
    resolved = resolve_secret_refs({"region": "!ENV ${PRESET_REGION:eu-west}"})
    secret = resolved["region"]
    assert isinstance(secret, SecretValue)
    assert secret.reveal() == "us-east"


def test_nested_leaves_resolve_through_dicts_and_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRESET_KEY", "abc")
    monkeypatch.delenv("PRESET_HOST", raising=False)
    resolved = resolve_secret_refs(
        {"headers": {"authorization": "!ENV ${PRESET_KEY}"}, "hosts": ["!ENV ${PRESET_HOST:localhost}", "plain"]}
    )
    assert isinstance(resolved["headers"]["authorization"], SecretValue)
    assert resolved["headers"]["authorization"].reveal() == "abc"
    assert resolved["hosts"] == ["localhost", "plain"]


def test_nested_absent_required_var_names_the_full_pointer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRESET_DEEP", raising=False)
    with pytest.raises(ValueError, match=r"PRESET_DEEP") as exc:
        resolve_secret_refs({"outer": {"inner": ["!ENV ${PRESET_DEEP}"]}})
    assert "/outer/inner/0" in str(exc.value)


def test_non_marker_and_non_string_values_pass_through_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRESET_X", raising=False)
    original = {
        "plain": "just a string",
        "looks_like_ref": "${PRESET_X}",  # no !ENV prefix → not a marker
        "count": 7,
        "flag": True,
        "nothing": None,
        "nums": [1, 2.5],
    }
    resolved = resolve_secret_refs(original)
    assert resolved == original


def test_malformed_marker_raises_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRESET_A", "a")
    monkeypatch.setenv("PRESET_B", "b")
    # Surrounding text / more than one reference is not a single secret reference.
    with pytest.raises(ValueError, match=r"malformed"):
        resolve_secret_refs({"url": "!ENV https://${PRESET_A}/${PRESET_B}"})


def test_input_is_not_mutated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRESET_TOKEN", "s3cr3t")
    original = {"token": "!ENV ${PRESET_TOKEN}", "nested": {"k": "!ENV ${PRESET_TOKEN}"}}
    resolve_secret_refs(original)
    assert original["token"] == "!ENV ${PRESET_TOKEN}"
    assert original["nested"] == {"k": "!ENV ${PRESET_TOKEN}"}


def test_a_resolved_value_names_the_reference_it_was_read_by(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRESET_TOKEN", "s3cr3t")
    secret = resolve_secret_refs({"token": "!ENV ${PRESET_TOKEN:none}"})["token"]
    assert isinstance(secret, ReferencedSecret)
    assert secret.reference == "!ENV ${PRESET_TOKEN:none}"
    assert "s3cr3t" not in repr(secret)


def test_references_taken_out_of_a_value_are_read_again_at_their_places_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRESET_TOKEN", "s3cr3t")
    text = "!ENV ${PRESET_TOKEN}"
    given = {"note": text, **resolve_secret_refs({"keys": ["plain", text]})}

    kept, places = take_out_secrets(given)

    assert kept == {"note": text, "keys": ["plain", None]}
    assert places == [(["keys", 1], text)]
    monkeypatch.setenv("PRESET_TOKEN", "rotated")
    opened = put_back_secrets(kept, places)
    assert opened["note"] == text
    assert opened["keys"][0] == "plain"
    assert opened["keys"][1].reveal() == "rotated"
    assert kept["keys"] == ["plain", None]


def test_a_secret_that_names_no_reference_is_refused_with_its_place() -> None:
    with pytest.raises(ValueError, match="/keys/0") as raised:
        take_out_secrets({"keys": [SecretValue("s3cr3t")]})
    assert "s3cr3t" not in str(raised.value)
