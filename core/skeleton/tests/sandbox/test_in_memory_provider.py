"""The in-memory provider's own acts on a persistent key's durable disks."""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import SANDBOX_DISKS, SandboxDisk, SandboxDiskLostError, SandboxPolicy, SandboxSessionSpec
from tai42_kit.sandbox import SandboxDiskGoneError

from .in_memory_provider import InMemorySandbox

_OPEN_POLICY = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)
_KEY = "ws-gone"


@pytest.fixture
def provider(ledger_redis: object, open_reach: None) -> InMemorySandbox:
    sandbox = InMemorySandbox()
    sandbox.bind_policy(_OPEN_POLICY)
    return sandbox


@pytest.mark.parametrize("disk", SANDBOX_DISKS)
async def test_a_wake_over_a_disk_gone_outside_the_platform_is_refused_as_that_disk_lost(
    provider: InMemorySandbox, disk: SandboxDisk
) -> None:
    spec = SandboxSessionSpec(
        image="img", workspace_key=_KEY, durability="persistent", ttl_seconds=60, home_path="/home/user"
    )
    session = await provider.create_session(spec)
    await provider.sleep_session(session.id)
    del provider._disk_maps(disk)[_KEY]
    with pytest.raises(SandboxDiskLostError) as refused:
        await provider.create_session(spec)
    assert str(refused.value) == f"{disk} lost: no marker"
    assert isinstance(refused.value.__cause__, SandboxDiskGoneError)
    assert refused.value.__cause__.disk == disk
