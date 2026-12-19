"""tai42-agents — the long-running agent kinds of the platform, each the engine of a session.

Nothing here is imported at package import time: each kind's module registers its kind
through the global ``tai42_app`` handle from ``tai42_contract.app``
(``tai42_app.agent_kinds.register``) and is loaded by the host through the manifest's
``agent-kind`` item's ``module`` field.
"""
