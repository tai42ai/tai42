"""What a host-process compute's runtime session needs and no marker, ledger row or record holds.

The facts file stands in the compute directory beside the compute record, outside the workspace,
and goes with the directory, so any worker builds the runtime session from it. It holds the
session's env, a credential, so only the provider's own user can read it and no error names a
value of it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, ValidationError
from tai42_contract.sandbox import SandboxError

FACTS_NAME = "session.json"


class SessionFacts(BaseModel):
    """A compute's workspace root, resolved, the base env of every exec in it, and the provider's own fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_path: str
    env: dict[str, SecretStr]
    fields: dict[str, JsonValue] = Field(default_factory=dict)


def write_session_facts(directory: Path, facts: SessionFacts) -> None:
    """Write the facts of the fresh compute ``directory``; facts already there fail it."""
    path = directory / FACTS_NAME
    payload = {
        "workspace_path": facts.workspace_path,
        "env": {name: value.get_secret_value() for name, value in facts.env.items()},
        "fields": facts.fields,
    }
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600), "w") as handle:
            json.dump(payload, handle)
    except OSError as exc:
        raise SandboxError(f"the session facts {path} cannot be written: {exc}") from exc


def read_session_facts(directory: Path) -> SessionFacts:
    """The facts of the compute ``directory``; raises :class:`SandboxError` where it is gone or they do not read."""
    path = directory / FACTS_NAME
    try:
        data = path.read_bytes()
    except FileNotFoundError as exc:
        raise SandboxError(f"the compute {directory} is gone") from exc
    except OSError as exc:
        raise SandboxError(f"the session facts {path} cannot be read: {exc}") from exc
    try:
        return SessionFacts.model_validate_json(data)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        named = "; ".join(f"{'.'.join(map(str, error['loc'])) or 'the file'}: {error['msg']}" for error in errors)
        # The validation error carries the file's text, the env among it: it is not chained.
        raise SandboxError(f"{path} holds no session facts: {named}") from None
