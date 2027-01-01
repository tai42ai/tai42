"""The referee lists' slots: what the app's build installed is what a gate asks, and an empty slot fails its reader."""

from __future__ import annotations

import pytest

from tai42_skeleton.app.template_delete_referees import CONFIGURATION_REFEREES
from tai42_skeleton.app.tool_referees import AUTOMATION_TOOL_REFEREES
from tai42_skeleton.ownership import referees


@pytest.mark.usefixtures("process_app_bound")
def test_the_build_installs_the_referee_lists() -> None:
    assert referees.automation_tool_referees() is AUTOMATION_TOOL_REFEREES
    assert referees.configuration_referees() is CONFIGURATION_REFEREES


@pytest.mark.parametrize("slot", ["automation_tool_referees", "configuration_referees"])
def test_a_slot_read_before_it_is_installed_raises_naming_it(monkeypatch: pytest.MonkeyPatch, slot: str) -> None:
    monkeypatch.setattr(referees, f"_{slot}", None)
    with pytest.raises(RuntimeError, match=slot):
        getattr(referees, slot)()
