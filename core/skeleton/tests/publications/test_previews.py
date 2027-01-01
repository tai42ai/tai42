"""Which versions answer at their preview addresses, and which version of an app is under test."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.publications import (
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
    PublishedFiles,
    UploadSource,
)
from tai42_contract.versioning.models import ActiveVersion, DocumentVersion

from tai42_skeleton.publications import previews
from tai42_skeleton.publications.bodies import content_body, empty_body, stored_body
from tai42_skeleton.publications.previews import preview_answers, version_under_test
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store
from tai42_skeleton.publications.store import PublicationRecord, publication_store


def _content(held: PublicationVersionBody) -> PublicationVersionBody:
    return content_body(held, files=PublishedFiles(count=1, bytes=5), source=UploadSource())


def _record(body: PublicationVersionBody, *, enabled: bool = True) -> PublicationRecord:
    ownership = PublicationOwnership(owner="alice", enabled=enabled)
    return PublicationRecord(7, "notes", ownership, ActiveVersion(record_id=7, version=1, body=body))


def _version(body: PublicationVersionBody) -> DocumentVersion:
    return DocumentVersion(version=2, body=stored_body(body), tags=[], created_at="t", is_current=False)


def test_a_version_of_files_with_content_answers() -> None:
    body = _content(empty_body("files"))
    assert preview_answers(_record(body), body, under_test=None)


@pytest.mark.parametrize("kind", ["files", "app", "pages"])
def test_a_version_with_no_content_does_not_answer(kind: str) -> None:
    body = empty_body(kind)
    assert not preview_answers(_record(body), body, under_test=None)


def test_no_version_of_a_disabled_publication_answers() -> None:
    files, app = _content(empty_body("files")), _content(empty_body("app"))
    assert not preview_answers(_record(files, enabled=False), files, under_test=None)
    assert not preview_answers(_record(app, enabled=False), app, under_test=_version(app))


def test_an_app_s_version_answers_where_it_is_the_one_under_test() -> None:
    live = _content(empty_body("app"))
    tested = _content(live)
    record = _record(live)
    assert preview_answers(record, tested, under_test=_version(tested))
    assert not preview_answers(record, live, under_test=_version(tested))
    assert not preview_answers(record, tested, under_test=None)


@pytest.mark.usefixtures("publications_pg")
async def test_an_app_has_a_version_under_test_while_its_owner_may_publish_not_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    granted = {"alice": True}
    asked: list[str] = []

    async def limits(principal_id: str) -> SimpleNamespace:
        asked.append(principal_id)
        return SimpleNamespace(values=SimpleNamespace(publish_not_live=granted[principal_id]))

    monkeypatch.setattr(previews, "effective_limits", limits)
    store = publication_store()
    ownership = PublicationOwnership(owner="alice")
    record = await store.create("board", empty_body("app"), ownership, PublicationSettings())

    assert await version_under_test(record, PublicationSettingsRow()) is None
    assert asked == []

    published = await store.publish("board", _content(record.live.body), live=False)
    row = await publication_settings_store().get(record.document_id)
    under_test = await version_under_test(record, row)
    assert under_test is not None
    assert under_test.version == published.version

    granted["alice"] = False
    assert await version_under_test(record, row) is None
    assert asked == ["alice", "alice"]
