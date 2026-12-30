"""The per-person settings at the session's open seam: the count under the person's lock — an expired session among
it until it is closed —, the tier from the template's sandbox profile and the reach, the profile's disk class carried
onto the session's compute, and the deadline from the lifetime, past which an input is refused at the route and one
queued before it is dropped ``expired`` by the holder's own expire.

Each case acts as the neutral member ``e2e-lim-one`` and clears after it every override it sets on them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import LIMITS_NEUTRAL_MEMBERS
from tai42_e2e.principals import ensure_human
from tai42_e2e.sandbox_profiles import create_sandbox_profile
from tai42_e2e.session_log import event, events
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_computes import compute_records
from tai42_e2e_fixtures.sandbox_disks import DISK_CLASS_FIELD, ROOT_SETTING

from ._limits_support import key_of

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

_MEMBER = "e2e-lim-one"
(_PRINCIPAL,) = LIMITS_NEUTRAL_MEMBERS[_MEMBER]

#: A lifetime a session reaches within a case once it is open.
_SHORT_LIFETIME_SECONDS = 8

#: A lifetime a session outlives a turn's start and an input queued behind it in.
_QUEUEING_LIFETIME_SECONDS = 15

#: How long a session of either lifetime is waited for to read ``expired``.
_EXPIRY_DEADLINE = 40.0

#: Every override these cases set, cleared.
_CLEARED: dict[str, Any] = {"max_open_sessions": None, "max_lifetime_seconds": None}


async def _person(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[ApiClient, ApiClient]:
    root = stack.api(port=stack.port_a)
    await ensure_human(root, _PRINCIPAL)
    return root, await key_of(stack, root, uniq, _PRINCIPAL)


async def _template_under(root: ApiClient, api: ApiClient, uniq: Callable[[str], str], **limits: Any) -> str:
    """A template of the person's naming a sandbox profile of ``limits`` shared with them; its name."""
    profile = await create_sandbox_profile(root, uniq, shared_with=[_PRINCIPAL], **limits)
    return await template(api, uniq, sandbox_profile=profile)


async def _open_count(api: ApiClient) -> int:
    return len([row for row in (await api.get("/api/sessions"))["items"] if row["state"] != "closed"])


async def _close_all(api: ApiClient) -> None:
    for row in (await api.get("/api/sessions"))["items"]:
        if row["state"] != "closed":
            await api.post(f"/api/sessions/{row['id']}/close", json={"force": True})


async def test_the_open_past_the_open_sessions_limit_is_refused_and_a_race_takes_one(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api = await _person(limits_stack, uniq)
    agent = await template(api, uniq)
    used = await _open_count(api)
    await root.put(f"/api/limits/{_MEMBER}", json={"max_open_sessions": used + 1})
    try:
        raced = await asyncio.gather(
            *(api.request_raw("POST", "/api/sessions", json={"agent": agent}) for _ in range(2))
        )
        assert sorted(response.status_code for response in raced) == [200, 429]
        (refused,) = [response for response in raced if response.status_code == 429]
        assert refused.json()["error"] == (
            f"you have {used + 1} open sessions; the limit is {used + 1}. Close one to open another."
        )
        source = next(response.json()["data"]["id"] for response in raced if response.status_code == 200)
        forked = await api.request_raw("POST", f"/api/sessions/{source}/fork", json={})
        assert forked.status_code == 429
    finally:
        await root.put(f"/api/limits/{_MEMBER}", json={"max_open_sessions": None})
        await _close_all(api)


async def test_the_network_reach_decides_the_tier_at_the_open(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api = await _person(limits_stack, uniq)
    asks_internal = await _template_under(root, api, uniq, network="internal")
    asks_none = await _template_under(root, api, uniq, network="none")
    opened = await api.post("/api/sessions", json={"agent": asks_internal})
    assert opened["network"] == "internal"
    await root.put(f"/api/limits/{_MEMBER}", json={"network_reach": "tools-only"})
    try:
        assert await refusal_of(api, "POST", "/api/sessions", json={"agent": asks_internal}) == (
            400,
            f"your network reach is platform tools only; agent {asks_internal} asks for network internal",
        )
        assert (await api.post("/api/sessions", json={"agent": asks_none}))["network"] == "none"
        assert await refusal_of(api, "POST", f"/api/sessions/{opened['id']}/fork", json={}) == (
            400,
            f"your network reach is platform tools only; agent {asks_internal} asks for network internal",
        )
    finally:
        await root.put(f"/api/limits/{_MEMBER}", json={"network_reach": None})
        await _close_all(api)


async def test_the_disk_class_of_the_template_s_profile_is_the_session_s_and_reaches_its_compute(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api = await _person(limits_stack, uniq)
    sandbox_root = limits_stack.config.env[ROOT_SETTING]
    try:
        classed = await opened(api, await _template_under(root, api, uniq, disk_class="fast-ssd"))
        plain = await opened(api, await template(api, uniq))
        assert (
            (await api.get(f"/api/sessions/{classed}"))["disk_class"],
            (await api.get(f"/api/sessions/{plain}"))["disk_class"],
        ) == ("fast-ssd", None)
        (classed_compute,) = compute_records(sandbox_root, classed)
        (plain_compute,) = compute_records(sandbox_root, plain)
        assert (classed_compute.fields[DISK_CLASS_FIELD], plain_compute.fields[DISK_CLASS_FIELD]) == ("fast-ssd", None)
    finally:
        await _close_all(api)


async def test_an_expired_session_counts_toward_the_open_sessions_limit_until_it_is_closed(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api = await _person(limits_stack, uniq)
    agent = await template(api, uniq)
    used = await _open_count(api)
    limits = {"max_open_sessions": used + 1, "max_lifetime_seconds": _SHORT_LIFETIME_SECONDS}
    await root.put(f"/api/limits/{_MEMBER}", json=limits)
    try:
        session_id = await opened(api, agent)
        await state(api, session_id, "expired", deadline=_EXPIRY_DEADLINE)
        assert await refusal_of(api, "POST", "/api/sessions", json={"agent": agent}) == (
            429,
            f"you have {used + 1} open sessions; the limit is {used + 1}. Close one to open another.",
        )
        await close(api, session_id)
        await state(api, session_id, "closed")
        assert (await api.request_raw("POST", "/api/sessions", json={"agent": agent})).status_code == 200
    finally:
        await root.put(f"/api/limits/{_MEMBER}", json=_CLEARED)
        await _close_all(api)


async def test_an_input_past_the_deadline_is_refused_and_one_queued_before_it_is_dropped_expired(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api = await _person(limits_stack, uniq)
    agent = await template(api, uniq, kind_settings={"hold": True})
    await root.put(f"/api/limits/{_MEMBER}", json={**_CLEARED, "max_lifetime_seconds": _QUEUEING_LIFETIME_SECONDS})
    try:
        session_id = await opened(api, agent)
        await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
        await event(api, session_id, "turn.started")
        queued = await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
        assert queued["turn"] is None
        await state(api, session_id, "expired", deadline=_EXPIRY_DEADLINE)

        status, error = await refusal_of(api, "POST", f"/api/sessions/{session_id}/input", json={"text": "late"})
        assert status == 409
        assert error.startswith(f"session {session_id} expired at ")
        # The stop reaches the holder, whose deadline check expires the session before it runs anything; where the
        # walk (every minute here) expired it first, the stop finds no turn and the walk's expire is the same act.
        stopped = await api.request_raw("POST", f"/api/sessions/{session_id}/stop", json={})
        assert stopped.status_code in {200, 409}
        expired = await event(api, session_id, "session.expired")
        assert expired["data"]["cause"] == "lifetime"
        logged = await events(api, session_id)
        (dropped,) = [frame for frame in logged if frame["event"] == "input.dropped"]
        assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (queued["input_id"], "expired")
        names = [frame["event"] for frame in logged]
        assert (names.count("turn.started"), names.count("session.expired")) == (1, 1)
        assert names.index("session.expired") > names.index("turn.ended")
    finally:
        await root.put(f"/api/limits/{_MEMBER}", json=_CLEARED)
        await _close_all(api)
