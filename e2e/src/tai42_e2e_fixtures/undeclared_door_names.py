"""The names the undeclared-door input route answers under, importable without registering the route."""

from __future__ import annotations

#: The door name the route's handler enters the input seam under: no plugin and no core declaration holds it.
UNDECLARED_DOOR = "e2e-undeclared"

#: The route's path; ``{session_id}`` the session the input is written to.
UNDECLARED_DOOR_INPUT_PATH = "/api/e2e/sessions/{session_id}/undeclared-door-input"

__all__ = ["UNDECLARED_DOOR", "UNDECLARED_DOOR_INPUT_PATH"]
