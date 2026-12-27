"""The mode of the backup import in progress: ``skip`` outside one, and the innermost import's inside."""

from __future__ import annotations

import pytest

from tai42_kit.backup.import_mode import bound_import_mode, current_import_mode


def test_the_mode_outside_an_import_is_skip() -> None:
    assert current_import_mode() == "skip"


def test_an_import_s_mode_holds_until_it_ends_and_an_inner_import_has_its_own() -> None:
    with bound_import_mode("overwrite"):
        assert current_import_mode() == "overwrite"
        with bound_import_mode("skip"):
            assert current_import_mode() == "skip"
        assert current_import_mode() == "overwrite"
    assert current_import_mode() == "skip"


def test_an_import_that_raises_leaves_no_mode_behind() -> None:
    with pytest.raises(ConnectionError), bound_import_mode("overwrite"):
        raise ConnectionError("the store is down")
    assert current_import_mode() == "skip"
