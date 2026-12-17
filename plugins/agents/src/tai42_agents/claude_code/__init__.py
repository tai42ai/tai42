"""The ``claude_code`` agent kind, registered by this package's import."""

from tai42_contract.app import tai42_app

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.declaration import ClaudeCodeDeclaration
from tai42_agents.claude_code.kind.claude_code_kind import ClaudeCodeKind

tai42_app.agent_kinds.register(ClaudeCodeKind())

__all__ = ["ClaudeCodeDeclaration", "ClaudeCodeKind", "compose_options"]
