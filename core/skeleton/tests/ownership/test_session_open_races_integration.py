"""A REAL Postgres exercise of a session's open racing the removal of the account that opens it, in both orders.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from tai42_contract.ownership import OwnerEndedError
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE
from tai42_contract.sessions import AgentTemplate

from tai42_skeleton.access_control import principal_lifecycle, role_surface
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.operations.sessions import session_open
from tai42_skeleton.ownership import principal_end
from tai42_skeleton.ownership import standing as standing_module
from tai42_skeleton.sandbox_profiles.ownership import stored_profile

from ._acts_world import ActsWorld, acting_as, acts_world, column, interleave
from ._held import Held

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


@pytest.fixture(autouse=True)
def _access_control_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standing_module, "access_control_settings", lambda: AccessControlSettings(enable=True))


async def _open_as_the_maker(world: ActsWorld) -> Callable[[], Awaitable[str]]:
    """The maker's open with everything before its write read, the request that writes it left to run."""
    template = AgentTemplate(name="assistant", version=1, kind="scripted", instructions="be brief")
    with acting_as(world.maker):
        limits = await effective_limits(world.maker)
        profile = await stored_profile(DEFAULT_SANDBOX_PROFILE)

    async def write() -> str:
        with acting_as(world.maker):
            return await session_open.insert_counted(
                limits=limits,
                template=template,
                keep_running=False,
                profile=profile,
                network="none",
                state_lifetime=None,
            )

    return write


async def _remove_the_maker(world: ActsWorld) -> None:
    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, None)


async def _create_the_maker_again(world: ActsWorld) -> None:
    await role_surface.seed_default_roles()
    await principal_lifecycle.create_principal(
        world.maker, kind="human", display_name="Max", created_by=world.admin, role="viewer"
    )


async def test_a_removal_waits_for_an_open_in_flight_and_ends_its_session(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    write = await _open_as_the_maker(world)
    held = Held(session_open.count_open_sessions)
    monkeypatch.setattr(session_open, "count_open_sessions", held)

    opened, removed = await interleave(held, write(), lambda: _remove_the_maker(world))

    assert not isinstance(opened, BaseException), opened
    assert not isinstance(removed, BaseException), removed
    commands = "SELECT array_agg(kind ORDER BY id) FROM session_commands WHERE session_id = %s"
    assert await column(commands, opened) == ["open", "expire", "remove"]
    assert await column("SELECT removal_at <= now() FROM sessions WHERE id = %s", opened) is True


async def test_an_open_that_reaches_its_write_during_the_removal_is_refused_and_the_id_is_given_again(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    write = await _open_as_the_maker(world)
    held = Held(principal_end.record_principal_end)
    monkeypatch.setattr(principal_end, "record_principal_end", held)

    removed, opened = await interleave(held, _remove_the_maker(world), write)

    assert not isinstance(removed, BaseException), removed
    assert isinstance(opened, OwnerEndedError), opened
    assert str(opened) == (
        f"a record of kind session cannot be owned by principal {world.maker}: the principal has ended"
    )
    assert await column("SELECT count(*) FROM sessions WHERE owner = %s", world.maker) == 0
    await _create_the_maker_again(world)
