"""The path the session-holder route answers under, importable without registering the route."""

from __future__ import annotations

#: The route's path; ``{session_id}`` the session asked about.
SESSION_HOLDER_PATH = "/api/e2e/sessions/{session_id}/holder"

__all__ = ["SESSION_HOLDER_PATH"]
