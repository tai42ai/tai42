"""What a runtime session of the fake sandbox provider needs of its compute and no ledger row or record holds.

The file stands in the compute directory beside the compute record, outside the workspace and the home, so any worker
builds the runtime session from it, and goes with the directory. It holds the session's env, a credential, so only the
provider's own user can read it and no error names a value of it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr
from tai42_contract.sandbox import SandboxError

_FACTS_NAME = "session.json"


@dataclass(frozen=True)
class SessionFacts:
    """A compute's workspace and home directories, resolved, its session's env and its environment's image."""

    workspace_path: str
    home_path: str
    env: dict[str, SecretStr]
    image: str | None


def write_session_facts(directory: Path, facts: SessionFacts) -> None:
    """Write the facts of the fresh compute ``directory``."""
    path = directory / _FACTS_NAME
    payload = {
        "workspace_path": facts.workspace_path,
        "home_path": facts.home_path,
        "env": {name: value.get_secret_value() for name, value in facts.env.items()},
        "image": facts.image,
    }
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600), "w") as handle:
            json.dump(payload, handle)
    except OSError as exc:
        raise SandboxError(f"the session facts {path} cannot be written: {exc}") from exc


def read_session_facts(directory: Path) -> SessionFacts:
    """The facts of the compute ``directory``; raises :class:`SandboxError` where the compute is gone."""
    path = directory / _FACTS_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SandboxError(f"the compute {directory} is gone") from exc
    except OSError as exc:
        raise SandboxError(f"the session facts {path} cannot be read: {exc}") from exc
    return SessionFacts(
        workspace_path=payload["workspace_path"],
        home_path=payload["home_path"],
        env={name: SecretStr(value) for name, value in payload["env"].items()},
        image=payload["image"],
    )


__all__ = ["SessionFacts", "read_session_facts", "write_session_facts"]
