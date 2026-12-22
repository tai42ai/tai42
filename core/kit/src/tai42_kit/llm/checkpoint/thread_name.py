"""The one check that a checkpoint store can keep a thread of a given name, made before anything is written."""

from __future__ import annotations

from tai42_kit.llm.checkpoint.providers import checkpoint_provider


def check_checkpoint_thread_name(provider: str | None, name: str) -> None:
    """Raise where the store ``provider`` names cannot keep a thread of ``name``; nothing is written.

    ``None`` is the deployment's configured checkpoint provider. Called before a run does any work, so a run whose
    thread no save could write is refused before its first step.
    """
    from tai42_kit.llm.checkpoint.checkpoint_registry import configured_store

    resolved_provider, _conn = configured_store(provider, None)
    checkpoint_provider(resolved_provider).check_thread_name(name)
