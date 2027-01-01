"""The engine door's declaration: the Studio page it names."""

from __future__ import annotations

from tai42_skeleton.sessions.engine_door import ENGINE_DOOR


def test_the_engine_door_names_the_agents_page() -> None:
    assert ENGINE_DOOR.studio_page == "agents"
