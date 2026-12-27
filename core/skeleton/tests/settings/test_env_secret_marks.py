"""The masked-key set (``effective_secret_keys``): the operator's marks (``TAI_ENV_SECRET_KEYS``)."""

from __future__ import annotations

import pytest

from tai42_skeleton.settings.env_secret_marks import effective_secret_keys, env_secret_marks_settings


def test_the_stored_marks_deduped_and_sorted() -> None:
    stored = {"TAI_ENV_SECRET_KEYS": "ZED_MARK,ACME_SECRET,ZED_MARK"}
    assert effective_secret_keys(stored, deployment_set=False) == ("ACME_SECRET", "ZED_MARK")


def test_no_stored_marks_masks_nothing() -> None:
    assert effective_secret_keys({}, deployment_set=False) == ()


def test_the_marks_come_from_the_stored_settings_not_from_what_the_process_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAI_ENV_SECRET_KEYS", "LOADED")
    env_secret_marks_settings.cache_clear()
    assert effective_secret_keys({"tai_env_secret_keys": "WRITTEN"}, deployment_set=False) == ("WRITTEN",)
    assert effective_secret_keys({}, deployment_set=False) == ()


def test_marks_the_deployment_sets_win_over_a_stored_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_ENV_SECRET_KEYS", "DEPLOYED")
    env_secret_marks_settings.cache_clear()
    assert effective_secret_keys({"TAI_ENV_SECRET_KEYS": "STALE"}, deployment_set=True) == ("DEPLOYED",)


# ---------------------------------------------------------------------------
# the marks variable's parse / format / merge helpers
# ---------------------------------------------------------------------------


def test_marks_variable_name() -> None:
    from tai42_skeleton.settings.env_secret_marks import SECRET_MARKS_ENV_VAR

    assert SECRET_MARKS_ENV_VAR == "TAI_ENV_SECRET_KEYS"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, []),
        ("", []),
        (" , ,", []),
        ("A", ["A"]),
        (" B , A ,, B ", ["B", "A"]),
    ],
)
def test_parse_secret_marks_trims_drops_empties_and_dedupes_in_order(raw: str | None, expected: list[str]) -> None:
    from tai42_skeleton.settings.env_secret_marks import parse_secret_marks

    assert parse_secret_marks(raw) == expected


def test_format_secret_marks_joins_with_commas() -> None:
    from tai42_skeleton.settings.env_secret_marks import format_secret_marks

    assert format_secret_marks(["B", "A"]) == "B,A"
    assert format_secret_marks([]) == ""


def test_merge_secret_marks_is_an_ordered_union() -> None:
    from tai42_skeleton.settings.env_secret_marks import merge_secret_marks

    assert merge_secret_marks("B, A", ["A", "C", "C"]) == "B,A,C"
    assert merge_secret_marks(None, ["X"]) == "X"
    assert merge_secret_marks("X", []) == "X"


def test_the_settings_group_parses_through_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.settings.env_secret_marks import EnvSecretMarksSettings

    monkeypatch.setenv("TAI_ENV_SECRET_KEYS", " B , A ,, B ")
    assert EnvSecretMarksSettings().secret_keys == ["B", "A"]
