"""The interactions facet a text's owner is read through, for the stand-in apps of the extension tests."""

from __future__ import annotations

from tai42_contract.ownership import RecordFrame


class FramedInteractions:
    """The interactions facet of a run dispatched under ``record_frames``, outermost first."""

    def __init__(self) -> None:
        self.record_frames: tuple[RecordFrame, ...] = ()

    def current_record_frames(self) -> tuple[RecordFrame, ...]:
        return self.record_frames
