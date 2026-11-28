"""The ledger checks have teeth: each FAILS loudly against a provider that breaks exactly the
recovery property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_ledger` against deliberately
non-conformant fakes: one whose destroy of a listed object drops its key's kept disks.
"""

from __future__ import annotations

import pytest

from tai42_kit.sandbox import LabelledObject
from tai42_kit.sandbox.conformance_ledger import check_recovery_keeps_the_disks_of_a_compute_with_no_row

from .fakes import FAKE_CONFORMANCE_CONFIG, FakeSandbox, with_permissive_policy


class _DiskDroppingSandbox(FakeSandbox):
    """A provider whose destroy of a listed object removes its key's kept disks with it."""

    async def _destroy_labelled_object(self, obj: LabelledObject) -> None:
        await super()._destroy_labelled_object(obj)
        await self._remove_workspace_disks(obj.workspace_key)


async def test_a_walk_s_destroy_of_a_compute_with_no_row_that_drops_its_disks_is_caught() -> None:
    with pytest.raises(AssertionError, match="did not keep its disks"):
        await check_recovery_keeps_the_disks_of_a_compute_with_no_row(
            with_permissive_policy(_DiskDroppingSandbox()), FAKE_CONFORMANCE_CONFIG
        )
