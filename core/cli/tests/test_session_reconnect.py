"""How a session attach's reconnect options resolve: the flag, then the environment variable, then the default."""

from __future__ import annotations

import pytest
import typer

from tai42_cli.commands import _session_reconnect


def test_reconnect_options_default_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_session_reconnect.RECONNECT_INTERVAL_ENV, raising=False)
    monkeypatch.delenv(_session_reconnect.RECONNECT_ATTEMPTS_ENV, raising=False)
    assert _session_reconnect.resolve_reconnect_interval(None) == 1.0
    assert _session_reconnect.resolve_reconnect_attempts(None) == 10


def test_reconnect_env_beats_the_default_and_the_flag_beats_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_CLI_RECONNECT_INTERVAL_SECONDS", "2.5")
    monkeypatch.setenv("TAI_CLI_RECONNECT_ATTEMPTS", "4")
    assert _session_reconnect.resolve_reconnect_interval(None) == 2.5
    assert _session_reconnect.resolve_reconnect_attempts(None) == 4
    assert _session_reconnect.resolve_reconnect_interval(0.5) == 0.5
    assert _session_reconnect.resolve_reconnect_attempts(7) == 7


@pytest.mark.parametrize("value", ["soon", "0", "-1", "nan", "inf"])
def test_a_reconnect_interval_that_is_no_positive_number_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_session_reconnect.RECONNECT_INTERVAL_ENV, value)
    with pytest.raises(typer.BadParameter):
        _session_reconnect.resolve_reconnect_interval(None)


@pytest.mark.parametrize("value", ["many", "1.5", "0", "-1"])
def test_reconnect_attempts_that_are_no_positive_whole_number_fail_loudly(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_session_reconnect.RECONNECT_ATTEMPTS_ENV, value)
    with pytest.raises(typer.BadParameter):
        _session_reconnect.resolve_reconnect_attempts(None)


def test_a_non_positive_reconnect_flag_names_its_option() -> None:
    with pytest.raises(typer.BadParameter, match="reconnect interval") as interval:
        _session_reconnect.resolve_reconnect_interval(0)
    with pytest.raises(typer.BadParameter, match="reconnect attempts") as attempts:
        _session_reconnect.resolve_reconnect_attempts(0)
    assert interval.value.param_hint == "--reconnect-interval"
    assert attempts.value.param_hint == "--reconnect-attempts"
