"""A stored file's record write that fails with no text: the error the act raises names the failure's type."""

from __future__ import annotations

from tai42_skeleton.storage.stored_files import StoredFileRecordLandingError, StoredFileRecordsRemovalError

from .._textless_errors import textless_errors


@textless_errors
def test_a_record_s_landing_and_removal(error: Exception) -> None:
    name = type(error).__name__
    assert str(StoredFileRecordLandingError("a.md", error)) == (
        f"the landing of the record of a.md raised, so it may or may not stand; its object was removed: {name}"
    )
    assert str(StoredFileRecordsRemovalError(["a.md", "b.md"], error)) == (
        f"deleted a.md, b.md; the removal of their records raised, so each may or may not stand: {name}"
    )
