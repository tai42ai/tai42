"""The ``claude_code`` agent kind: its declaration, and the options its engine runs on."""

from tai42_agents.claude_code.composition import compose_options
from tai42_agents.claude_code.declaration import ClaudeCodeDeclaration

__all__ = ["ClaudeCodeDeclaration", "compose_options"]
