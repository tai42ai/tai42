"""The default agent file every template starts from: the one copy of its text, its two fixed lines first."""

from __future__ import annotations

from typing import Final

#: The default agent file: it forbids a secret in the workspace and says when to reach for the platform's docs tools.
DEFAULT_AGENT_INSTRUCTIONS: Final = (
    "Never write a secret into the workspace: what you were given to sign in with is in your environment and your "
    "home, and nowhere else.\n"
    "When you need to know how this platform works — its tools, routes, settings or concepts — use its docs tools "
    "before guessing.\n"
)

__all__ = ["DEFAULT_AGENT_INSTRUCTIONS"]
