"""The settings schema as the config-profile suites read it: the one field read from an environment variable."""

from __future__ import annotations

from typing import Any

from tai42_e2e.stack import TaiStack


async def schema_field(stack: TaiStack, env_var: str) -> dict[str, Any]:
    """The settings-schema row of the field read from ``env_var``, as the stack's default replica answers."""
    schema = await stack.api().get("/api/config/settings-schema")
    rows = [field for group in schema["groups"] for field in group["fields"] if field["env_var"] == env_var]
    assert len(rows) == 1, f"expected one settings-schema field for {env_var}: {rows}"
    return rows[0]
