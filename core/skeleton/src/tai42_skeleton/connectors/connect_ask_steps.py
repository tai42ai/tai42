"""The connect-ask steps registered on the connections facade, in registration order.

A module that needs a word before a session's connect ask is answered registers its step at import,
so every boot and reload registers it again: an epoch build stages the steps into a fresh generation
promoted with the build, and a start clears the generation it registers into.
"""

from __future__ import annotations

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


#: Runs its block on no registered steps and no staging; on exit those of entry are back.
registrations_fresh = _GENERATION.fresh


#: The staged generation an epoch build registers into: opened, promoted, or dropped on a failed build.
begin_staging = _GENERATION.begin
commit_staging = _GENERATION.commit
abort_staging = _GENERATION.abort
