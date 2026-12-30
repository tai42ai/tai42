"""The frames of the dispatches in flight: the records they run under, and the preset stages a park captures.

A dispatch under an owned record pushes the record's frame for its duration (:func:`record_frame`), a
preset's its stage with it (:func:`preset_frame`). A run stored to go on later, or a job made from it,
keeps the record frames and is run under them again (:func:`record_frames_bound`); the outermost
dispatch of a run leaves them in force, for the run was started under them.

A park sorts the stage frames it sits under by where each preset's result reappears after the resume: the answer the
driver's continuation receives, the resumed drive's terminal, a chained run's terminal fired along
its routing. A nested run's end passes the frames its starting run pushed around it
(:func:`stages_dispatched_under`).

The frames live in context variables holding immutable tuples, so concurrent sibling calls each
see only their own ancestors' frames. The outermost dispatch of a run opens an empty stage stack and
records the door's run face (:func:`run_stage_scope`); a platform drive of a park binds the stages
the park captured and opens an empty stage stack of its own (:func:`drive_output_stages`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final

from tai42_contract.interactions import RunFailed, chained_lineage, current_run_face, get_chained_resume
from tai42_contract.ownership import OwnedKind, RecordFrame
from tai42_contract.presets import PRESET_KIND, PresetOutputStage, PresetParkStages, preset_output_failed_outcome
from tai42_kit.presets import PresetOutputError

from tai42_skeleton.tools.output_stages import apply_output_stages


@dataclass(frozen=True, eq=False)
class StageFrame:
    """One preset dispatch in flight: its stage and where it sits, read when the dispatch started.

    ``face`` is the run face the dispatch ran under, ``routing_key`` the chain routing bound around
    it, ``lineage_len`` how many chained calls it had crossed.
    """

    stage: PresetOutputStage
    face: object
    routing_key: str | None
    lineage_len: int


@dataclass(frozen=True, eq=False, slots=True)
class _RecordInFlight:
    """One record frame in force and the run face its dispatch ran under, :data:`_CARRIED` for one bound again."""

    frame: RecordFrame
    face: object


#: The face of the frames a stored run or a job is run under again: no run made those dispatches itself.
_CARRIED: Final = object()

# An immutable tuple per context: sibling tasks each see exactly their own ancestors' frames.
_STAGE_FRAMES: ContextVar[tuple[StageFrame, ...]] = ContextVar("tai42_preset_stage_frames", default=())
_RECORD_FRAMES: ContextVar[tuple[_RecordInFlight, ...]] = ContextVar("tai42_record_frames", default=())


# The run face of the door the current run entered through; ``None`` inside a platform drive,
# whose door stages are carried by the drive's own stages.
_DOOR_FACE: ContextVar[object | None] = ContextVar("tai42_preset_door_face", default=None)
# The stages of the park a platform drive is driving; ``None`` outside a drive.
_DRIVE_STAGES: ContextVar[PresetParkStages | None] = ContextVar("tai42_preset_drive_stages", default=None)


@contextmanager
def record_frame(kind: OwnedKind, name: str) -> Iterator[None]:
    """Push the frame of the record ``name`` of ``kind`` for the duration of what is dispatched under it."""
    in_flight = _RecordInFlight(RecordFrame(kind=kind.key, name=name), current_run_face())
    token = _RECORD_FRAMES.set((*_RECORD_FRAMES.get(), in_flight))
    try:
        yield
    finally:
        _RECORD_FRAMES.reset(token)


@contextmanager
def record_frames_bound(frames: Iterable[RecordFrame]) -> Iterator[None]:
    """Run a stored run or a job under ``frames``, outermost first, in place of the record frames around it."""
    token = _RECORD_FRAMES.set(tuple(_RecordInFlight(frame, _CARRIED) for frame in frames))
    try:
        yield
    finally:
        _RECORD_FRAMES.reset(token)


def current_record_frames() -> tuple[RecordFrame, ...]:
    """The records every dispatch in flight here runs under, outermost first."""
    return tuple(in_flight.frame for in_flight in _RECORD_FRAMES.get())


def run_record_frames() -> tuple[RecordFrame, ...]:
    """The records the run in force is dispatched under, outermost first, without those of its own dispatches.

    A run stored here goes on after the dispatch it made returned, so that dispatch's record is no longer in flight.
    """
    face = current_run_face()
    return tuple(in_flight.frame for in_flight in _RECORD_FRAMES.get() if in_flight.face is not face)


@contextmanager
def run_stage_scope() -> Iterator[None]:
    """Open a run's own empty frame stack and record its door face, for the run's outermost dispatch."""
    frames_token = _STAGE_FRAMES.set(())
    face_token = _DOOR_FACE.set(current_run_face())
    try:
        yield
    finally:
        _DOOR_FACE.reset(face_token)
        _STAGE_FRAMES.reset(frames_token)


@contextmanager
def drive_output_stages(stages: PresetParkStages | None) -> Iterator[None]:
    """Bind ``stages``, the stages of the park being driven, around the drive, with an empty frame stack."""
    stages_token = _DRIVE_STAGES.set(stages)
    frames_token = _STAGE_FRAMES.set(())
    face_token = _DOOR_FACE.set(None)
    try:
        yield
    finally:
        _DOOR_FACE.reset(face_token)
        _STAGE_FRAMES.reset(frames_token)
        _DRIVE_STAGES.reset(stages_token)


def current_drive_output_stages() -> PresetParkStages | None:
    """The stages of the park the current platform drive is driving, or ``None`` outside a drive."""
    return _DRIVE_STAGES.get()


@contextmanager
def stage_frame(stage: PresetOutputStage) -> Iterator[None]:
    """Push ``stage``'s frame for the duration of the preset's forward."""
    routing = get_chained_resume()
    frame = StageFrame(
        stage=stage,
        face=current_run_face(),
        routing_key=routing.chain_key if routing is not None else None,
        lineage_len=len(chained_lineage()),
    )
    token = _STAGE_FRAMES.set((*_STAGE_FRAMES.get(), frame))
    try:
        yield
    finally:
        _STAGE_FRAMES.reset(token)


@contextmanager
def preset_frame(preset: str, stage: PresetOutputStage | None) -> Iterator[None]:
    """Push the frames of the dispatch of ``preset`` for the duration of its forward: its record's, and its stage's."""
    with record_frame(PRESET_KIND, preset), nullcontext() if stage is None else stage_frame(stage):
        yield


def capture_park_stages(chain_keys: Sequence[str]) -> PresetParkStages | None:
    """The stages a park raised here records, sorted by where each preset's result reappears.

    Each frame of the current stack, innermost first, is an ``answer`` stage when it ran under the
    asking run's face, a ``terminal`` stage when it ran under the door's face, a ``chained`` stage
    (under its routing's key) when a driver crossed that routing below it, and is otherwise a
    dispatch around a nested run, whose own end record keeps its stage. Inside a drive the park also
    keeps the drive's terminal stages and the drive's chained stages whose keys are in
    ``chain_keys``, the chained calls the park records; the drive's answer stages belonged to the
    answered ask. ``None`` when nothing is recorded.
    """
    ask_face = current_run_face()
    lineage = chained_lineage()
    door_face = _DOOR_FACE.get()
    answer: list[PresetOutputStage] = []
    terminal: list[PresetOutputStage] = []
    chained: dict[str, list[PresetOutputStage]] = {}
    for frame in reversed(_STAGE_FRAMES.get()):
        if frame.face is ask_face:
            answer.append(frame.stage)
        elif door_face is not None and frame.face is door_face:
            terminal.append(frame.stage)
        elif frame.routing_key is not None and frame.routing_key in lineage[frame.lineage_len :]:
            chained.setdefault(frame.routing_key, []).append(frame.stage)
    drive = _DRIVE_STAGES.get()
    if drive is not None:
        terminal.extend(drive.terminal)
        for key, stages in drive.chained.items():
            if key in chain_keys:
                chained.setdefault(key, []).extend(stages)
    if not (answer or terminal or chained):
        return None
    return PresetParkStages(answer=answer, terminal=terminal, chained=chained)


def stages_dispatched_under(face: object) -> list[PresetOutputStage]:
    """The stages of the preset dispatches in flight that the run of ``face`` made, innermost first."""
    return [frame.stage for frame in reversed(_STAGE_FRAMES.get()) if frame.face is face]


async def settle_chained_terminal(chain_key: str, result: Any) -> Any:
    """``result`` with the current drive's chained stages for ``chain_key`` applied.

    A ``RunFailed`` passes through; a refusal settles to a ``RunFailed`` naming the preset.
    """
    drive = _DRIVE_STAGES.get()
    return await settle_by_stages(drive.chained.get(chain_key, []) if drive is not None else [], result)


async def settle_by_stages(stages: Sequence[PresetOutputStage], result: Any) -> Any:
    """``result`` with ``stages`` applied; a ``RunFailed`` passes through, a refusal is one naming the preset."""
    failure: dict[str, Any] | None = None
    try:
        return await apply_output_stages(stages, result)
    except PresetOutputError as exc:
        failure = preset_output_failed_outcome(exc.preset, str(exc))
    return RunFailed(outcome=failure)
