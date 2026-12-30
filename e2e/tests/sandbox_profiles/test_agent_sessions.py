"""An agent's sessions are made from the sandbox profile its template names, read once as each opens.

Over ``ownership_stack`` (access control on, the fake sandbox provider, sessions walked every second):

- a session keeps the profile's name and its five values, which are what its sandbox is created with, and a sharee's
  is made from the owner's profile, whoever reaches it;
- a CPU or memory limit, which the provider here does not hold, is refused as a profile naming it is saved, and an
  edit that leaves a standing one as it is saves;
- a change of the profile's values, or of the profile the template names, reaches the next open and no session that
  stands; a fork reads its own version's profile anew;
- a profile unshared from the template's owner, disabled or deleted refuses the next open and the next fork, and a
  session that stands goes on;
- a transferred template reads its profile with its new owner's right;
- the idle time a session sleeps after is its profile's;
- an open and a fork under a named profile are timed beside the same under the default one, each figure a property of
  the case in the run's report.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable
from typing import Any, Literal

import pytest
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.sandbox_profiles import SANDBOX_PROFILES_PATH, create_sandbox_profile, sandbox_profile_path
from tai42_e2e.seeded_records import seed_sandbox_profile
from tai42_e2e.seeding import ROOT_OWNER_ID
from tai42_e2e.session_log import event, input_reply
from tai42_e2e.session_rows import session_compute, state
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing, out_of_reach
from tai42_e2e.timing import timed
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:sandbox",
    "kind:versioning",
    "mutable",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
)

#: What a session keeps of the profile it is made from.
_SNAPSHOT = ("sandbox_profile", "network", "cpu", "memory_mb", "disk_class", "idle_seconds")

#: An idle time a session reaches within a case.
_SHORT_IDLE_SECONDS = 3

#: How many opens, and forks, each figure is the median of.
_TIMED_ACTS = 5


# -- helpers ---------------------------------------------------------------------------------------


async def _snapshot(api: ApiClient, session_id: str) -> dict[str, Any]:
    view = await api.get(f"/api/sessions/{session_id}")
    return {field: view[field] for field in _SNAPSHOT}


async def _forked(api: ApiClient, session_id: str) -> str:
    """A fork of the idle session, opened; its id."""
    forked = str((await api.post(f"/api/sessions/{session_id}/fork", json={}))["id"])
    await event(api, forked, "session.opened")
    return forked


async def _name_profile(api: ApiClient, agent: str, profile: str | None) -> None:
    """Save a version of ``agent`` naming ``profile``, its active one from now on."""
    body = {"kind": FAKE_KIND, "instructions": "Answer in one line.", "sandbox_profile": profile}
    await api.post(f"/api/agents/{agent}/versions", json=body)


# -- what a session is made from -------------------------------------------------------------------


async def test_a_sharee_s_session_is_made_with_the_values_of_the_owner_s_profile(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root, owner, sharee = stack.api(), person_key(stack, uniq), person_key(stack, uniq)
    owner_api, sharee_api = owner.api(stack.base_url()), sharee.api(stack.base_url())
    limits: dict[str, Any] = {"network": "none", "disk_class": "fast-ssd", "idle_seconds": 900}
    profile = await create_sandbox_profile(root, uniq, shared_with=[owner.owner_id], **limits)
    agent = await template(owner_api, uniq, sandbox_profile=profile)
    await owner_api.post(f"/api/agents/{agent}/share", json={"with": [sharee.owner_id]})
    assert await refusal_of(sharee_api, "GET", sandbox_profile_path(profile)) == (
        404,
        out_of_reach("sandbox profile", profile),
    )

    session = await opened(sharee_api, agent)

    held = {"sandbox_profile": profile, "cpu": None, "memory_mb": None}
    assert await _snapshot(sharee_api, session) == {**held, **limits}
    await close(sharee_api, session)


async def test_a_cap_the_provider_cannot_hold_is_refused_at_the_create_and_the_edit(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = ownership_stack.api()
    name, standing = uniq("capped"), await create_sandbox_profile(root, uniq)
    before = await root.get(sandbox_profile_path(standing))
    refusal = "this provider does not enforce the resource caps"

    body = {"name": name, "idle_seconds": 60, "cpu": 0.5, "memory_mb": 512}
    assert await root.post(SANDBOX_PROFILES_PATH, json=body, expect=400) == {"error": f"{refusal} cpu, memory_mb"}
    assert name not in await listed_rows(root, SANDBOX_PROFILES_PATH)
    refused = await root.put(sandbox_profile_path(standing), json={"memory_mb": 512}, expect=400)
    assert refused == {"error": f"{refusal} memory_mb"}
    assert await root.get(sandbox_profile_path(standing)) == before

    # Written past the save, as a restored backup writes one.
    restored = uniq("restored")
    seed_sandbox_profile(ownership_stack, restored, owner=ROOT_OWNER_ID, idle_seconds=60, cpu=0.5)
    edited = await root.put(sandbox_profile_path(restored), json={"description": "x", "cpu": 0.5})
    assert (edited["description"], edited["cpu"]) == ("x", 0.5)


async def test_a_change_of_values_reaches_the_next_open_and_fork_and_no_session_that_stands(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root, owner = stack.api(), person_key(stack, uniq)
    api = owner.api(stack.base_url())
    before: dict[str, Any] = {"network": "none", "disk_class": "fast-ssd", "idle_seconds": 900}
    after: dict[str, Any] = {"network": "egress", "disk_class": None, "idle_seconds": 1200}
    profile = await create_sandbox_profile(root, uniq, shared_with=[owner.owner_id], **before)
    held = {"sandbox_profile": profile, "cpu": None, "memory_mb": None}
    agent = await template(api, uniq, sandbox_profile=profile)
    standing = await opened(api, agent)

    await root.put(sandbox_profile_path(profile), json=after)

    next_opened, forked = await opened(api, agent), await _forked(api, standing)
    assert await _snapshot(api, standing) == {**held, **before}
    assert await _snapshot(api, next_opened) == {**held, **after}
    assert await _snapshot(api, forked) == {**held, **after}
    for session in (standing, next_opened, forked):
        await close(api, session)


async def test_a_template_naming_another_profile_opens_its_next_session_from_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root, owner = stack.api(), person_key(stack, uniq)
    api = owner.api(stack.base_url())
    first, second = [
        await create_sandbox_profile(root, uniq, shared_with=[owner.owner_id], idle_seconds=idle) for idle in (600, 700)
    ]
    agent = await template(api, uniq, sandbox_profile=first)
    standing = await opened(api, agent)

    await _name_profile(api, agent, second)
    from_second = await opened(api, agent)
    await _name_profile(api, agent, None)
    from_default = await opened(api, agent)
    # A fork is of its source's version of the template, whose profile stands as it was.
    forked = await _forked(api, standing)

    made_from = {session: await _snapshot(api, session) for session in (standing, from_second, from_default, forked)}
    assert {session: kept["sandbox_profile"] for session, kept in made_from.items()} == {
        standing: first,
        from_second: second,
        from_default: DEFAULT_SANDBOX_PROFILE,
        forked: first,
    }
    assert (made_from[standing]["idle_seconds"], made_from[from_second]["idle_seconds"]) == (600, 700)
    for session in made_from:
        await close(api, session)


# -- a profile out of the owner's use --------------------------------------------------------------


@pytest.mark.parametrize(
    ("taken", "status", "refusal"),
    [
        ("unshared", 404, "is not yours or does not exist"),
        ("disabled", 409, "is disabled"),
        ("deleted", 404, "does not exist (deleted)"),
    ],
)
async def test_a_profile_its_owner_may_not_use_refuses_the_next_open_and_fork_and_a_standing_session_goes_on(
    ownership_stack: TaiStack,
    uniq: Callable[[str], str],
    taken: Literal["unshared", "disabled", "deleted"],
    status: int,
    refusal: str,
) -> None:
    stack = ownership_stack
    root, owner = stack.api(), person_key(stack, uniq)
    api = owner.api(stack.base_url())
    if taken == "unshared":
        profile = await create_sandbox_profile(root, uniq, shared_with=[owner.owner_id])
    else:
        profile = uniq("own")
        seed_sandbox_profile(stack, profile, owner=owner.owner_id, idle_seconds=1800)
    agent = await template(api, uniq, sandbox_profile=profile)
    standing = await opened(api, agent)

    if taken == "unshared":
        await root.post(sandbox_profile_path(profile, "/unshare"))
    elif taken == "disabled":
        await act_on_team_thing(root, "sandbox-profiles", profile, "disable")
    else:
        await api.delete(sandbox_profile_path(profile))

    for path, body in (("/api/sessions", {"agent": agent}), (f"/api/sessions/{standing}/fork", {})):
        assert await refusal_of(api, "POST", path, json=body) == (status, f"sandbox profile {profile} {refusal}")
    assert (await api.get(f"/api/agents/{agent}"))["sandbox_profile"] == profile
    assert await input_reply(api, standing, "still here") == "echo: still here"
    assert (await _snapshot(api, standing))["sandbox_profile"] == profile
    await close(api, standing)


async def test_a_transferred_template_reads_its_profile_with_its_new_owner_s_right(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root, owner, receiver = stack.api(), person_key(stack, uniq), person_key(stack, uniq)
    receiver_api = receiver.api(stack.base_url())
    profile = await create_sandbox_profile(root, uniq, shared_with=[owner.owner_id])
    agent = await template(owner.api(stack.base_url()), uniq, sandbox_profile=profile)

    await act_on_team_thing(root, "agents", agent, "transfer", to=receiver.owner_id)

    assert (await receiver_api.get(f"/api/agents/{agent}"))["sandbox_profile"] == profile
    assert await refusal_of(receiver_api, "POST", "/api/sessions", json={"agent": agent}) == (
        404,
        out_of_reach("sandbox profile", profile),
    )
    reached = await create_sandbox_profile(root, uniq, shared_with=[receiver.owner_id])
    await _name_profile(receiver_api, agent, reached)
    session = await opened(receiver_api, agent)
    assert (await _snapshot(receiver_api, session))["sandbox_profile"] == reached
    await close(receiver_api, session)


# -- the idle time ---------------------------------------------------------------------------------


async def test_a_session_sleeps_after_its_profile_s_idle_time(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner = person_key(stack, uniq)
    api = owner.api(stack.base_url())
    profile = await create_sandbox_profile(
        stack.api(), uniq, shared_with=[owner.owner_id], idle_seconds=_SHORT_IDLE_SECONDS
    )
    under_default = await opened(api, await template(api, uniq))
    short = await opened(api, await template(api, uniq, sandbox_profile=profile))

    await event(api, short, "session.asleep", deadline=_SHORT_IDLE_SECONDS + 15.0)

    assert await session_compute(api, under_default) == "running"
    assert await input_reply(api, short, "awake") == "echo: awake"
    for session in (under_default, short):
        await close(api, session)


# -- what a profile costs --------------------------------------------------------------------------


async def _closed(api: ApiClient, session_id: str) -> None:
    await close(api, session_id)
    await state(api, session_id, "closed")


async def test_an_open_and_a_fork_under_a_named_profile_are_timed_beside_the_default(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    stack = ownership_stack
    owner = person_key(stack, uniq)
    api = owner.api(stack.base_url())
    profile = await create_sandbox_profile(stack.api(), uniq, shared_with=[owner.owner_id])
    agents = {
        DEFAULT_SANDBOX_PROFILE: await template(api, uniq),
        profile: await template(api, uniq, sandbox_profile=profile),
    }
    sources = {named: await opened(api, agent) for named, agent in agents.items()}
    doors: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for named, agent in agents.items():
        doors["open", named] = ("/api/sessions", {"agent": agent})
        doors["fork", named] = (f"/api/sessions/{sources[named]}/fork", {})
    taken: dict[tuple[str, str], list[float]] = {door: [] for door in doors}

    # The two profiles take turns, so what else the stack does weighs on both alike.
    for _ in range(_TIMED_ACTS):
        for (act, named), (path, body) in doors.items():
            session, milliseconds = await timed(api.post(path, json=body))
            assert session["sandbox_profile"] == named
            taken[act, named].append(milliseconds)
            await event(api, session["id"], "session.opened")
            await _closed(api, session["id"])

    for (act, named), figures in taken.items():
        under = "default" if named == DEFAULT_SANDBOX_PROFILE else "named"
        record_property(f"{act}_under_{under}_profile_ms", round(statistics.median(figures), 1))
    for source in sources.values():
        await close(api, source)
