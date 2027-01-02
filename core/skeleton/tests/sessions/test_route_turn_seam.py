"""The route's side of a session's turn is the one the app set; a turn opened before it is set is an error."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

from tai42_skeleton.sessions import route_turn
from tai42_skeleton.sessions.route_turn import RouteTurnHooks


def test_a_route_turn_with_no_hooks_set_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_turn, "_hooks", None)

    with pytest.raises(RuntimeError, match="no route hooks"):
        route_turn.route_turn_hooks()


def test_the_hooks_set_are_the_ones_served(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_turn, "_hooks", None)
    hooks = create_autospec(RouteTurnHooks, instance=True)

    route_turn.set_route_turn_hooks(hooks)

    assert route_turn.route_turn_hooks() is hooks
