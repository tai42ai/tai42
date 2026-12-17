"""The cache mark a model loop's system prompt carries."""

from __future__ import annotations

from typing import Any

from tai42_kit.llm.models import system_prompt_cache_mark
from tai42_kit.llm.settings import llm_loop_settings


def system_prompt_content_kwargs(
    provider: str, system_prompt: str | None, system_content_kwargs: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The ``system_content_kwargs`` a loop hands :func:`~tai42_kit.llm.runtime.build_system_message`.

    The caller's own ``system_content_kwargs`` stand as given, an empty dict among them. Where it
    gives none, a non-empty ``system_prompt`` takes ``provider``'s default cache mark while
    ``LLM_LOOP_SYSTEM_PROMPT_CACHE_DEFAULT`` is on, and an empty one takes none. The default read
    for an unknown provider raises ``ValueError``.
    """
    if system_content_kwargs is not None:
        return system_content_kwargs
    if not system_prompt or not llm_loop_settings().system_prompt_cache_default:
        return None
    return system_prompt_cache_mark(provider)
