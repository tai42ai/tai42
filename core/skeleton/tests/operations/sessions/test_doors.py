"""The sessions door's declaration: the Studio page it names."""

from __future__ import annotations

from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR


def test_the_sessions_door_names_the_agents_page() -> None:
    assert API_SESSIONS_DOOR.studio_page == "agents"
