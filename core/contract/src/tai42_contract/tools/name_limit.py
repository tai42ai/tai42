"""The longest tool name the platform binds to a model."""

from __future__ import annotations

from typing import Final

#: The longest tool name the platform binds to a model: the strictest bound among the kit's providers
#: (OpenAI function names).
TOOL_NAME_MAX_LEN: Final[int] = 64
