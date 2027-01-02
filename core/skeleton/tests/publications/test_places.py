"""The keys of a version's bytes, and the place they stand in, which no stored file is written on or under."""

from __future__ import annotations

from contextlib import nullcontext

import pytest

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.publications.places import app_archive_key, store_place, version_file_key, version_place
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.storage.stored_files import create_stored_file, put_stored_file, write_stored_file

_OWNED = StoredFileOwnership(owner="alice")


async def _never() -> None:
    raise AssertionError("the refusal comes before any write")


def test_a_version_s_bytes_stand_under_its_store_and_its_preview() -> None:
    assert store_place("s1") == "publications/s1"
    assert version_place("s1", "abcd1234") == "publications/s1/abcd1234"
    assert version_file_key("s1", "abcd1234", "css/site.css") == "publications/s1/abcd1234/css/site.css"
    assert app_archive_key("s1", "abcd1234") == "publications/s1/abcd1234.tar"


@pytest.mark.parametrize("key", ["publications", "publications/s1", "publications/s1/abcd1234/index.html"])
@pytest.mark.parametrize(
    "write",
    [
        lambda key: create_stored_file(key, _OWNED, _never, _never, standing=nullcontext()),
        lambda key: put_stored_file(key, _OWNED, _never, _never),
        lambda key: write_stored_file(key, _never, _never),
    ],
    ids=["create", "put", "write"],
)
async def test_no_stored_file_is_written_on_or_under_the_publications_place(write, key: str) -> None:
    with pytest.raises(BadRequestError) as refused:
        await write(key)
    assert str(refused.value) == (
        f"'{key}' is under the publications' place 'publications', which is written only through "
        "POST /api/publications/{name}/versions, DELETE /api/publications/{name} "
        "and POST /api/backup/publication-files"
    )
