"""``liveness_file_at`` points the liveness settings at the path given for its block alone."""

from __future__ import annotations

import os
from pathlib import Path

from tai42_kit.liveness.settings import backend_liveness_settings
from tai42_kit.liveness.testing import liveness_file_at


def test_the_settings_read_the_path_inside_the_block_and_the_one_before_after(tmp_path: Path) -> None:
    before = os.environ.get("TAI_BACKEND_LIVENESS_PATH")
    with liveness_file_at(tmp_path / "liveness") as path:
        assert path == tmp_path / "liveness"
        assert backend_liveness_settings().path == path
    assert os.environ.get("TAI_BACKEND_LIVENESS_PATH") == before
    assert backend_liveness_settings().path != tmp_path / "liveness"
