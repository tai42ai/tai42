"""The marker among the paths, the listing and the tar members of the files verbs."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxDirEntry, SandboxPlatformPathError

from tai42_kit.sandbox.session_marker import check_not_marker, entries_without_marker, is_marker_member

_ROOT = "/ws"
_MARKER = f"{_ROOT}/{SESSION_MARKER_NAME}"
_DEEPER = f"{_ROOT}/sub/{SESSION_MARKER_NAME}"


def test_the_marker_is_refused_naming_the_caller_s_path_and_its_name_elsewhere_is_not() -> None:
    with pytest.raises(SandboxPlatformPathError, match=r"^path a/link is the platform's$"):
        check_not_marker(_MARKER, root=_ROOT, path="a/link")
    check_not_marker(_DEEPER, root=_ROOT, path="sub")


def test_the_marker_leaves_the_root_s_listing_alone() -> None:
    entries = [
        SandboxDirEntry(name=name, kind="file", bytes=1, modified_at=datetime(2020, 1, 1, tzinfo=UTC))
        for name in (SESSION_MARKER_NAME, "kept")
    ]
    assert [entry.name for entry in entries_without_marker(entries, target=_ROOT, root=_ROOT)] == ["kept"]
    assert entries_without_marker(entries, target=f"{_ROOT}/sub", root=_ROOT) == entries


@pytest.mark.parametrize(
    ("name", "target", "is_it"),
    [
        (SESSION_MARKER_NAME, _ROOT, True),
        (f"./{SESSION_MARKER_NAME}", _ROOT, True),
        (f"./sub/{SESSION_MARKER_NAME}", _ROOT, False),
        (f"./{SESSION_MARKER_NAME}", f"{_ROOT}/sub", False),
        (".", _ROOT, False),
    ],
)
def test_a_member_is_the_marker_where_it_names_it_under_the_directory_the_tar_is_of(
    name: str, target: str, is_it: bool
) -> None:
    assert is_marker_member(name, target=target, root=_ROOT) is is_it
