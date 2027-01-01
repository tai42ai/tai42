"""The publications' stores over one in-memory Postgres."""

from __future__ import annotations

import pytest

from .._fakes.publications_pg import FakePublicationsPg, serve_fake_publications_pg


@pytest.fixture
def publications_pg(monkeypatch: pytest.MonkeyPatch) -> FakePublicationsPg:
    """The publications, their versions and their settings over a fresh in-memory Postgres."""
    return serve_fake_publications_pg(monkeypatch)
