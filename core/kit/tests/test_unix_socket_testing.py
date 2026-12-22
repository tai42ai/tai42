"""The unix socket directory for tests binds a socket in the directory whatever its path's length."""

from __future__ import annotations

import os
import socket
from pathlib import Path

from tai42_kit.unix_socket_testing import unix_socket_dir_at

_SUN_PATH_BYTES = 108


def test_a_socket_binds_in_a_directory_whose_absolute_path_is_past_the_sun_path_limit(tmp_path: Path) -> None:
    directory = tmp_path / ("d" * _SUN_PATH_BYTES)
    directory.mkdir()
    start = Path.cwd()
    with unix_socket_dir_at(directory) as relative, socket.socket(socket.AF_UNIX) as sock:
        assert not relative.is_absolute()
        sock.bind(str(relative / "bound.sock"))
        assert Path.cwd() == directory
    assert Path.cwd() == start
    assert len(os.fsencode(directory / "bound.sock")) > _SUN_PATH_BYTES
    assert (directory / "bound.sock").is_socket()
