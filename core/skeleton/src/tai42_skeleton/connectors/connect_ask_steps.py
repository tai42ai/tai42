"""The connect-ask steps registered on the connections facade, in registration order.

A module that needs a word before a session's connect ask is answered registers its step at import,
so every boot and reload registers it again: an epoch build stages the steps into a fresh generation
promoted with the build, and a start clears the generation it registers into.
"""

from __future__ import annotations

from contextlib import AbstractContextManager

from tai42_contract.connectors.connect_ask import ConnectAskStep
from tai42_kit.registry import StagedGeneration

_GENERATION: StagedGeneration[list[ConnectAskStep]] = StagedGeneration(list)


def register_connect_ask_step(step: ConnectAskStep) -> None:
    """Append ``step`` to the write-target generation; a step registered twice in one generation is refused."""
    target = _GENERATION.write_target()
    if step in target:
        raise ValueError(f"connect-ask step {step!r} already registered")
    target.append(step)


def connect_ask_steps() -> tuple[ConnectAskStep, ...]:
    """The COMMITTED generation's steps, in registration order — the request-path read."""
    return tuple(_GENERATION.committed())


def reset_registry() -> None:
    """Clear the write-target generation (the staged one while a build stages, else the committed one)."""
    _GENERATION.write_target().clear()


def registrations_fresh() -> AbstractContextManager[None]:
    """Run the block on no registered steps and no staging; on exit those of entry are back."""
    return _GENERATION.fresh()


def begin_staging() -> None:
    """Open a fresh staged generation the epoch build registers into."""
    _GENERATION.begin()


def commit_staging() -> None:
    """Promote the staged generation to committed in one reference assignment; a no-op when none is open."""
    _GENERATION.commit()


def abort_staging() -> None:
    """Drop the staged generation on a failed build; a no-op when none is open."""
    _GENERATION.abort()
