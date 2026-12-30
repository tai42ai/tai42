"""The fixture package index's PyPI documents: the project's describes its latest release, and each release has one of
its own."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tai42_e2e.pkgsource import FixturePackageIndex, IndexWheel

pytestmark = pytest.mark.needs("no-stack")

_PROJECT = "e2e-index-probe"


@pytest.fixture
def index(tmp_path: Path) -> Iterator[FixturePackageIndex]:
    index = FixturePackageIndex()
    for version in ("0.1.0", "0.2.0"):
        wheel = tmp_path / f"e2e_index_probe-{version}-py3-none-any.whl"
        index.register(IndexWheel(project=_PROJECT, version=version, path=wheel, sha256="0" * 64))
    index.start()
    try:
        yield index
    finally:
        index.stop()


def test_the_project_document_describes_the_latest_release(index: FixturePackageIndex) -> None:
    document = httpx.get(f"{index.url}/pypi/{_PROJECT}/json").json()

    assert document["info"]["version"] == "0.2.0"
    assert set(document["releases"]) == {"0.1.0", "0.2.0"}


def test_an_older_release_has_a_document_of_its_own(index: FixturePackageIndex) -> None:
    answer = httpx.get(f"{index.url}/pypi/{_PROJECT}/0.1.0/json")

    assert answer.status_code == 200, answer.text
    assert answer.json()["info"]["name"] == _PROJECT
    assert answer.json()["info"]["version"] == "0.1.0"


@pytest.mark.parametrize("path", [f"{_PROJECT}/0.3.0", "e2e-unknown/0.1.0"])
def test_a_release_the_index_does_not_hold_is_a_404(index: FixturePackageIndex, path: str) -> None:
    assert httpx.get(f"{index.url}/pypi/{path}/json").status_code == 404
