"""The model call's hold on a thread: how long it lasts unrefreshed and how often it is refreshed, from the env."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from tai42_skeleton.settings.model_call import ModelCallSettings


def test_a_threads_hold_lasts_a_minute_and_is_refreshed_every_twenty_seconds() -> None:
    settings = ModelCallSettings()
    assert (settings.thread_lease_seconds, settings.thread_lease_refresh_seconds) == (60, 20)


@pytest.mark.parametrize("refresh", ["10", "11"])
def test_a_refresh_at_or_above_the_thread_lease_is_refused(monkeypatch: pytest.MonkeyPatch, refresh: str) -> None:
    monkeypatch.setenv("TAI_MODEL_CALL_THREAD_LEASE_SECONDS", "10")
    monkeypatch.setenv("TAI_MODEL_CALL_THREAD_LEASE_REFRESH_SECONDS", refresh)
    refusal = (
        f"TAI_MODEL_CALL_THREAD_LEASE_REFRESH_SECONDS ({refresh}) must be below "
        "TAI_MODEL_CALL_THREAD_LEASE_SECONDS (10)"
    )
    with pytest.raises(ValidationError, match=re.escape(refusal)):
        ModelCallSettings()
