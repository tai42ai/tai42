"""Tool-binding engine — the impl body behind the ``app.tools`` facet.

Owns every tool/toolkit/remote-MCP binding path: manifest gating, extension
stacking, FastMCP registration, lookup, and direct invocation. State that the
lifecycle swaps on every ``start()`` (manifest, registries, the FastMCP server)
is read through the owning app so a reload is always visible here.
"""
