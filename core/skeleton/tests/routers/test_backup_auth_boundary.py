"""The backup router's auth boundary, pinned with access control ENABLED.

Every ``/api/backup/*`` door reads or writes a full-fidelity backup document that
can carry secret sections (env, access_control), or the published files, so all are AUTHED: a call
with no credential is rejected before the handler runs. This mounts the real
routes behind the real ``AuthAdapter`` stack and asserts the no-credential
rejection across every method/path.
"""

from __future__ import annotations

import pytest
from starlette.routing import Route

import tai42_skeleton.routers.backup as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [
    Route("/api/backup/sections", router.list_sections, methods=["GET"]),
    Route("/api/backup/export", router.export_backup, methods=["POST"]),
    Route("/api/backup/import", router.import_backup, methods=["POST"]),
    Route("/api/backup/publication-files", router.export_publication_files_archive, methods=["GET"]),
    Route("/api/backup/publication-files", router.import_publication_files_archive, methods=["POST"]),
]
_STANCES = {
    r"/api/backup/sections": AUTHED,
    r"/api/backup/export": AUTHED,
    r"/api/backup/import": AUTHED,
    r"/api/backup/publication-files": AUTHED,
}


@pytest.fixture
def guarded_client(monkeypatch):
    return boundary_client(monkeypatch, _ROUTES, _STANCES)


def test_sections_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/backup/sections").status_code in (401, 403)


def test_export_rejected_without_auth(guarded_client):
    assert guarded_client.post("/api/backup/export", json={"sections": []}).status_code in (401, 403)


def test_import_rejected_without_auth(guarded_client):
    assert guarded_client.post(
        "/api/backup/import", json={"document": {"version": 1, "sections": {}}, "sections": []}
    ).status_code in (401, 403)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_published_files_archive_is_rejected_without_auth(guarded_client, method):
    assert guarded_client.request(method, "/api/backup/publication-files").status_code in (401, 403)
