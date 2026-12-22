"""The platform's declaration to a resumed driver: whether it redelivers the drive that raised."""

from __future__ import annotations

import pytest

from tai42_contract.interactions import drive_is_redelivered, reset_drive_redelivery, set_drive_redelivery


def test_a_driver_told_nothing_is_refused():
    with pytest.raises(RuntimeError, match="nothing declared whether the platform redelivers the resume it drives"):
        drive_is_redelivered()


@pytest.mark.parametrize("redelivered", [True, False])
def test_a_driver_reads_what_the_innermost_resume_declares_and_the_reset_restores_it(redelivered: bool):
    outer = set_drive_redelivery(redelivered)
    try:
        assert drive_is_redelivered() is redelivered
        inner = set_drive_redelivery(not redelivered)
        assert drive_is_redelivered() is not redelivered
        reset_drive_redelivery(inner)
        assert drive_is_redelivered() is redelivered
    finally:
        reset_drive_redelivery(outer)
    with pytest.raises(RuntimeError):
        drive_is_redelivered()
