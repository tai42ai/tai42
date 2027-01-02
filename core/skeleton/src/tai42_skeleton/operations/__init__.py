"""The operations layer — typed async functions + declared metadata.

An operation is a plain async function decorated with ``decorator.operation``; the
decorator records its metadata into ``registry.operation_registry``. Routes are thin
adapters over operations (``adapter.register_operation_route``), the OpenAPI spec and
CLI derive from those routes, and the MCP tool surface projects from the registry
(``projection.project_operations``). One source; every management surface derives from it.
"""
