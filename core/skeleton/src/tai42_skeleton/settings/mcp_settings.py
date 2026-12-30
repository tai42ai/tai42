"""The installation's ``TAI_MCP_*`` settings of the MCP dispatch seam; an MCP server's own win over them.

Read at call time through the ``settings_cache`` accessor so a ``.env`` override applied by
the CLI bootstrap is honoured.
"""

from pydantic import Field
from pydantic.config import JsonDict
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache

# The mark of a field an MCP server may set its own value for.
OWN_OF_AN_MCP_SERVER: JsonDict = {"own_of": "MCP server"}


class MCPDispatchSettings(TaiBaseSettings):
    """``TAI_MCP_*`` call-timeout and schema-depth bounds for the MCP dispatch seam."""

    model_config = SettingsConfigDict(env_prefix="TAI_MCP_")

    call_timeout_seconds: float = Field(
        default=300,
        gt=0,
        json_schema_extra=OWN_OF_AN_MCP_SERVER,
        description=(
            "Seconds one call to a tool on a connected MCP server may take before it fails; raise it for long-running "
            "tools."
        ),
    )

    schema_max_depth: int = Field(
        default=50,
        gt=0,
        json_schema_extra=OWN_OF_AN_MCP_SERVER,
        description=(
            "Deepest nesting accepted in a connected MCP tool's input or output schema; a tool with a deeper schema is "
            "skipped."
        ),
    )


@settings_cache
def mcp_dispatch_settings() -> MCPDispatchSettings:
    """The cached :class:`MCPDispatchSettings` for this process."""
    return MCPDispatchSettings()
