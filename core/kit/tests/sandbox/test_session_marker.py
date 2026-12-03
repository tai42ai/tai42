"""The directory transfer's marker rule: a put's, read at the extraction's hook on each entry's landing path, and a
get's, read on the tar stream the runtime gives."""

from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

import pytest
from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxError, SandboxPlatformPathError

from tai42_kit.sandbox.session_marker import marker_refusing_filter, without_marker

_MARKER_BYTES = b"platform"


def _tar(*entries: tuple[str, str, str | bytes | None]) -> bytes:
    """A tar of ``(kind, name, value)`` entries: ``file`` with its bytes, ``sym``/``hard`` with their link, ``dir``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for kind, name, value in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                assert isinstance(value, bytes)
                info.size = len(value)
                archive.addfile(info, io.BytesIO(value))
                continue
            if kind == "dir":
                info.type = tarfile.DIRTYPE
            else:
                assert isinstance(value, str)
                info.type = tarfile.SYMTYPE if kind == "sym" else tarfile.LNKTYPE
                info.linkname = value
            archive.addfile(info)
    stream = buffer.getvalue()
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
        assert [member.name for member in archive.getmembers()] == [name for _, name, _ in entries]
    return stream


def _workspace(tmp_path: Path, *, marked: bool) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    if marked:
        (root / SESSION_MARKER_NAME).write_bytes(_MARKER_BYTES)
    os.symlink(".", root / "rootlink")
    os.symlink(SESSION_MARKER_NAME, root / "mark")
    (root / "sub").mkdir()
    return Path(os.path.realpath(root))


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return _workspace(tmp_path, marked=True)


@pytest.fixture
def unmarked_workspace(tmp_path: Path) -> Path:
    """A workspace whose marker is not written."""
    return _workspace(tmp_path, marked=False)


def _put(workspace: Path, stream: bytes) -> None:
    """Unpack ``stream`` into ``workspace`` as a runtime does: the filter over the members, then as the filter."""
    refuse = marker_refusing_filter(str(workspace))
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
        for member in archive.getmembers():
            refuse(member, str(workspace))
        archive.extractall(workspace, filter=refuse)  # noqa: S202 — the kit's filter is tarfile's data filter and more


def _landed(workspace: Path) -> set[str]:
    return {
        str(path.relative_to(workspace))
        for path in workspace.rglob("*")
        if path.name not in (SESSION_MARKER_NAME, "rootlink", "mark", "sub")
    }


_FORGED = b"forged"
_BEFORE = ("file", "a.txt", b"a")
# Names of a symbolic-link entry the extraction writes at the marker once it strips the trailing slash.
_TRAILING_SLASH_NAMES = {
    "with-a-trailing-slash": f"{SESSION_MARKER_NAME}/",
    "with-a-dot-and-a-trailing-slash": f"./{SESSION_MARKER_NAME}/",
    "through-a-workspace-link-with-a-trailing-slash": f"rootlink/{SESSION_MARKER_NAME}/",
    "through-a-parent-step-with-a-trailing-slash": f"sub/../{SESSION_MARKER_NAME}/",
}


@pytest.mark.parametrize(
    ("entries", "refused", "landed"),
    [
        pytest.param([_BEFORE, ("file", SESSION_MARKER_NAME, _FORGED)], SESSION_MARKER_NAME, set(), id="plain"),
        pytest.param(
            [_BEFORE, ("file", f"/{SESSION_MARKER_NAME}", _FORGED)], f"/{SESSION_MARKER_NAME}", set(), id="absolute"
        ),
        pytest.param(
            [_BEFORE, ("file", f"rootlink/{SESSION_MARKER_NAME}", _FORGED)],
            f"rootlink/{SESSION_MARKER_NAME}",
            set(),
            id="through-a-workspace-link",
        ),
        pytest.param(
            [_BEFORE, ("sym", "x", "."), ("file", f"x/{SESSION_MARKER_NAME}", _FORGED)],
            f"x/{SESSION_MARKER_NAME}",
            {"a.txt", "x"},
            id="through-a-link-the-tar-made",
        ),
        pytest.param(
            [_BEFORE, ("sym", "m", SESSION_MARKER_NAME), ("file", "m", _FORGED)],
            "m",
            {"a.txt", "m"},
            id="a-link-the-tar-made-to-the-marker",
        ),
        pytest.param(
            [_BEFORE, ("hard", "h", SESSION_MARKER_NAME), ("file", "h", _FORGED)], "h", set(), id="a-hard-link-entry"
        ),
        pytest.param(
            [_BEFORE, ("sym", SESSION_MARKER_NAME, "other.txt")],
            SESSION_MARKER_NAME,
            set(),
            id="a-symbolic-link-entry-at-the-marker",
        ),
        pytest.param(
            [_BEFORE, ("sym", f"rootlink/{SESSION_MARKER_NAME}", "other.txt")],
            f"rootlink/{SESSION_MARKER_NAME}",
            set(),
            id="a-symbolic-link-entry-at-the-marker-through-a-workspace-link",
        ),
        *(
            pytest.param([_BEFORE, ("sym", name, "other.txt")], name, set(), id=f"a-symbolic-link-entry-named-{shape}")
            for shape, name in _TRAILING_SLASH_NAMES.items()
        ),
        pytest.param(
            [_BEFORE, ("file", f"{SESSION_MARKER_NAME}/", _FORGED)],
            f"{SESSION_MARKER_NAME}/",
            set(),
            id="a-file-entry-named-with-a-trailing-slash",
        ),
    ],
)
def test_an_entry_landing_at_the_marker_is_refused_and_leaves_the_marker(
    workspace: Path, entries: list[tuple[str, str, str | bytes | None]], refused: str, landed: set[str]
) -> None:
    with pytest.raises(SandboxPlatformPathError, match=f"^path {refused} is the platform's$"):
        _put(workspace, _tar(*entries))
    assert not (workspace / SESSION_MARKER_NAME).is_symlink()
    assert (workspace / SESSION_MARKER_NAME).read_bytes() == _MARKER_BYTES
    assert _landed(workspace) == landed


@pytest.mark.parametrize("name", list(_TRAILING_SLASH_NAMES.values()), ids=list(_TRAILING_SLASH_NAMES))
def test_a_symbolic_link_entry_at_the_marker_s_path_is_refused_where_the_marker_is_not_written(
    unmarked_workspace: Path, name: str
) -> None:
    with pytest.raises(SandboxPlatformPathError, match=f"^path {name} is the platform's$"):
        _put(unmarked_workspace, _tar(_BEFORE, ("sym", name, "other.txt")))
    assert not os.path.lexists(unmarked_workspace / SESSION_MARKER_NAME)
    assert _landed(unmarked_workspace) == set()


def test_a_symbolic_link_entry_named_with_a_trailing_slash_lands_at_its_name(workspace: Path) -> None:
    _put(workspace, _tar(("file", "other.txt", b"o"), ("sym", "m/", "other.txt")))
    assert os.readlink(workspace / "m") == "other.txt"
    assert (workspace / SESSION_MARKER_NAME).read_bytes() == _MARKER_BYTES


def test_a_symbolic_link_entry_replaces_a_link_to_the_marker_and_leaves_the_marker(workspace: Path) -> None:
    _put(workspace, _tar(("file", "other.txt", b"o"), ("sym", "mark", "other.txt")))
    assert os.readlink(workspace / "mark") == "other.txt"
    assert (workspace / "mark").read_bytes() == b"o"
    assert (workspace / SESSION_MARKER_NAME).read_bytes() == _MARKER_BYTES


def test_a_directory_get_s_own_link_to_the_marker_lands_back(workspace: Path) -> None:
    _put(workspace, _tar(("sym", "mark", SESSION_MARKER_NAME)))
    assert os.readlink(workspace / "mark") == SESSION_MARKER_NAME
    assert (workspace / SESSION_MARKER_NAME).read_bytes() == _MARKER_BYTES


def test_a_tar_landing_nowhere_at_the_marker_lands_whole(workspace: Path) -> None:
    _put(
        workspace,
        _tar(
            ("file", "rootlink/other.txt", b"o"),
            ("dir", "d", None),
            ("file", "sub/x.txt", b"x"),
            ("sym", "l", "other.txt"),
        ),
    )
    assert _landed(workspace) == {"other.txt", "d", "sub/x.txt", "l"}
    assert (workspace / "l").read_bytes() == b"o"
    assert (workspace / SESSION_MARKER_NAME).read_bytes() == _MARKER_BYTES


def test_an_entry_escaping_the_destination_is_the_data_filter_s_refusal(workspace: Path) -> None:
    with pytest.raises(tarfile.OutsideDestinationError):
        _put(workspace, _tar(("file", "../out", b"o")))
    assert not (workspace.parent / "out").exists()


def test_a_directory_get_that_is_no_tar_stream_is_the_base_error() -> None:
    with pytest.raises(SandboxError, match=r"^get_file: the directory transfer is not a tar stream: ") as failed:
        without_marker(b"no tar stream", target="/ws", root="/ws")
    assert type(failed.value) is SandboxError
    assert isinstance(failed.value.__cause__, tarfile.TarError)
