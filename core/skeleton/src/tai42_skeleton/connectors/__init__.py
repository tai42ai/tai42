"""Connectors feature — the connections the installed items' connectors make, and their resolution.

Domain/wire models + ABCs live in ``tai42_contract.connectors``; this package owns the runtime
implementation (oauth/, store/, runtime/, service/, stdio/), reached on demand by the app and the
mcp adapter. A connection is handed out by the resolver (:mod:`.runtime.resolver`) at the moment
of use; the mcp-resident token-injection glue (:mod:`tai42_skeleton.connectors.token_injection`),
the structured error a connector's call answers with (:mod:`tai42_skeleton.connectors.structured_errors`)
and the connector-secret log rule (:mod:`tai42_skeleton.connectors.meta_log_redactor`) sit
alongside the engine.
"""
