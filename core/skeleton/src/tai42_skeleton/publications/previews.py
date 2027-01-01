"""Which version of an app is under test, and which versions answer at their preview addresses."""

from __future__ import annotations

from tai42_contract.publications import PublicationVersionBody
from tai42_contract.versioning.models import DocumentVersion

from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.publications.bodies import APP_KIND, read_body
from tai42_skeleton.publications.settings_store import PublicationSettingsRow
from tai42_skeleton.publications.store import PublicationRecord, publication_store


async def may_publish_not_live(owner: str) -> bool:
    """Whether the limits of ``owner`` let it publish without going live."""
    return (await effective_limits(owner)).values.publish_not_live


async def version_under_test(
    record: PublicationRecord, row: PublicationSettingsRow, *, read: DocumentVersion | None = None
) -> DocumentVersion | None:
    """The version under test of ``record``, ``row`` its settings; the owner's limits are read where the row has one.

    ``read`` is a version of ``record`` already read; where it is the one under test, no other is read.
    """
    if row.test_token is None:
        return None
    granted = await may_publish_not_live(record.ownership.owner)
    return await publication_store().test_version(record, row, publish_not_live=granted, read=read)


def preview_answers(
    record: PublicationRecord, body: PublicationVersionBody, *, under_test: DocumentVersion | None
) -> bool:
    """Whether the version of ``record`` whose body is ``body`` answers at its preview address.

    A version with content of an enabled publication does, an app's only where it is ``under_test``, the
    app's version under test.
    """
    if body.preview is None or not record.ownership.enabled:
        return False
    if body.kind != APP_KIND:
        return True
    return under_test is not None and read_body(under_test.body).preview == body.preview


__all__ = ["may_publish_not_live", "preview_answers", "version_under_test"]
