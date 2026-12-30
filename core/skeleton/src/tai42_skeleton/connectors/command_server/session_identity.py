"""What names a command sandbox session: one person under one sandbox profile."""

from __future__ import annotations

import hashlib
import json


def command_workspace_key(person: str, profile: str) -> str:
    """The workspace key of ``person``'s command sandbox under ``profile``, which its two disks are named from."""
    # JSON keeps the pair apart: no two pairs write one text.
    pair = json.dumps([person, profile])
    return f"connectors-{hashlib.sha256(pair.encode()).hexdigest()[:16]}"


def command_session_labels(person: str, profile: str) -> dict[str, str]:
    """The labels a command sandbox session carries."""
    return {"owner": person, "profile": profile}
