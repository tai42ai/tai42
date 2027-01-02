"""Tool-dispatch glue: convert a vendor tool into a callable with a synthesized signature.

Adapts a langchain ``BaseTool`` or an MCP ``mcp.Tool``. The generic JSON-Schema → pydantic
converter these adapters use lives in ``tai42_kit.utils.data.json_schema_util``.
"""
