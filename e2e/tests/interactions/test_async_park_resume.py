"""The async ``ask`` park lifecycle end to end, across a worker
boundary.

A consumer driver (the ``e2e_async_park_driver`` probe) binds a resume continuation tool
and calls ``ask(mode="async", expiry_at=...)`` on replica A under the execution identity its
door bound. The ask PARKS — it returns a ``SuspendedInteraction`` at once, never
blocking — and the stored generic continuation (``e2e_async_resume``) fires exactly
once when the park resolves, REBOUND to the STORED park identity (never the answerer's
or reaper's), carrying ``{interaction_id, ask_result, answered_by}`` and recording which branch it
resumed through, in which process, and under which identity.

Two legs cover the two resolutions:

* park -> answer -> resume: an answer through replica B's ``/answer`` door fires the
  continuation on B (a different worker than the park), which runs the ANSWER branch.
* park -> expiry -> resume: no answer arrives; after the deadline replica B's expiry
  reaper claims the park and fires the continuation, which runs the EXPIRY branch.

Each leg proves four facts about the resolution: it ran on a DIFFERENT worker than the
park (cross-worker resume), through the correct ANSWER/EXPIRY branch, EXACTLY ONCE, and
under the STORED park identity — the identity-rebind the seam guarantees. That last
assertion discriminates on each leg's own stack. The answer leg runs on an access-controlled
stack of its own: a restricted key parks and the stack's root key answers, so a resume that
dropped the rebind or fired under the answerer's identity would FAIL it. The expiry leg runs on
the access-control-off stack, where the reaper binds no identity, so a resume that dropped the
rebind (``None``) would FAIL it.

The continuation RPUSHes ``{"branch", "value", "pid", "identity"}`` onto
``e2e:rec:async_resume:{interaction_id}``; the specs read that record back through the
harness probe channel.

The multi-park "barrier" exercised below is a PROBE STAND-IN playing the consumer
role — the engine's real super-step barrier is a separate component. This leg proves
the platform park/resume seam under scrambled cross-worker resolution, not that
barrier."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.seeding import seed_editor_key
from tai42_e2e.stack import TaiStack

# The stack runs no backend, so the module is ``backendless`` — the async park
# mechanism touches no backend seam, so it runs on the default backend leg only
# instead of being re-run under rq and celery.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:tool_runs", "kind:interactions", "probe-tools", "topology:replicas", "store:redis"),
]


async def _resume_record(stack: TaiStack, interaction_id: str) -> dict | None:
    """The single continuation record for ``interaction_id`` on the probe channel, or
    ``None`` until it lands. Fails loudly if the continuation ever fires more than
    once — the exactly-once claim is the whole point of the park resolution."""
    records = stack.records(f"async_resume:{interaction_id}")
    if not records:
        return None
    assert len(records) == 1, f"the continuation fired more than once: {records}"
    return json.loads(records[0])


async def _park(
    stack: TaiStack, question: str, expiry_seconds: float, on_expiry: str = "kill", auth: str | None = None
) -> dict:
    """Drive the park on replica A and return the driver's frame
    (``interaction_id`` + the parking process pid). ``on_expiry`` selects what the reaper
    does at the deadline — ``"resume"`` fires the stored continuation, ``"kill"`` tears the
    chain down. ``auth`` is the token the MCP call authenticates with on an access-controlled
    stack. The submit can race the boot-time self-resync gate, so poll past a retriable
    ``reloading``."""
    async with stack.mcp(port=stack.port_a, auth=auth) as mcp:
        result = await mcp.call_tool(
            "e2e_async_park_driver",
            {"question": question, "expiry_seconds": expiry_seconds, "on_expiry": on_expiry},
        )
    return result.data


async def _multipark_completion(stack: TaiStack, super_step_id: str) -> dict | None:
    """The single super-step completion record for ``super_step_id``, or ``None`` until it
    lands. Fails loudly if the barrier ever mints more than one — exactly-once minting under
    scrambled resolution AND a concurrent redelivery is the whole point of this leg."""
    records = stack.records(f"multipark:{super_step_id}")
    if not records:
        return None
    assert len(records) == 1, f"the super-step minted more than one completion: {records}"
    return json.loads(records[0])


@pytest.mark.needs("setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1")
async def test_async_multipark_super_step_resolves_once(async_park_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    # The barrier here is a PROBE STAND-IN for the consumer role; the engine's real
    # super-step barrier is a separate component. This asserts the park/resume seam, not it.
    # Three concurrent async parks minted in ONE super-step (one driver call), resolved in
    # scrambled order across real workers: slot 2 answered on B, slot 1 answered on A, slot 0
    # left to B's expiry reaper. Slot 1's continuation is held in flight past the 1s reaper
    # interval so a redelivery LAPS the original fire — a concurrent redelivery during a live
    # drive. The barrier's idempotent apply (HSETNX) + single mint guard must yield EXACTLY
    # one completion carrying all three results, each slot applied once, every fire rebound to
    # the stored park identity.
    super_step_id = uniq("superstep")
    async with async_park_stack.mcp(port=async_park_stack.port_a) as mcp:
        result = await mcp.call_tool(
            "e2e_async_multipark_driver",
            {
                "super_step_id": super_step_id,
                "expiry_seconds": [2.0, 3600.0, 3600.0],
                "slow_slot": 1,
                "slow_seconds": 2.5,
                "on_expiry": "resume",
            },
        )
    frame = result.data
    interaction_ids = frame["interaction_ids"]
    stored_identity = frame["stored_identity"]
    assert len(interaction_ids) == 3

    # Answer two slots through DIFFERENT workers than the parking driver, in scrambled order;
    # leave slot 0 for the expiry reaper.
    api_a = async_park_stack.api(port=async_park_stack.port_a)
    api_b = async_park_stack.api(port=async_park_stack.port_b)
    answered2 = await api_b.post(f"/api/interactions/{interaction_ids[2]}/answer", json={"answer": "answer-2"})
    assert answered2["status"] == "answered"
    answered1 = await api_a.post(f"/api/interactions/{interaction_ids[1]}/answer", json={"answer": "answer-1"})
    assert answered1["status"] == "answered"

    completion = await wait_for_async(
        lambda: _multipark_completion(async_park_stack, super_step_id),
        deadline=25.0,
        message="the multi-park super-step never minted its single completion",
    )
    results = completion["results"]
    # Exactly one completion, carrying all three slot results — each slot applied once.
    assert set(results) == {"0", "1", "2"}
    assert results["0"]["value"] == "expired"  # slot 0 resolved by the expiry reaper
    assert results["1"]["value"] == json.dumps("answer-1")
    assert results["2"]["value"] == json.dumps("answer-2")
    # Every slot fired REBOUND to the STORED park identity — never the answerer's or reaper's
    # default (``None`` when the rebind is dropped).
    assert all(slot["identity"] == stored_identity for slot in results.values())


@pytest.mark.needs("kind:identity", "setting:seeded-access-control")
async def test_async_park_answer_resumes_across_workers(
    async_park_authz_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = async_park_authz_stack
    # The restricted key that parks: an editor-role principal's owned key.
    key_id = uniq("park-editor-key")
    restricted_token = seed_editor_key(stack.infra, stack.resources, owner_id=uniq("park-editor"), key_id=key_id)
    question = uniq("question")
    # Park on A under the restricted key, with a far expiry so the reaper never races the answer.
    frame = await _park(stack, question, expiry_seconds=3600, auth=restricted_token)
    interaction_id = frame["interaction_id"]
    park_pid = frame["pid"]
    # The park stored the identity its MCP door bound: the restricted key.
    assert frame["stored_identity"] == key_id, frame

    # Answer through replica B's door with the stack's root key: this door claims the answer and
    # fires the stored continuation on B — a different worker than the one that parked on A.
    api_b = stack.api(port=stack.port_b)
    answered = await api_b.post(
        f"/api/interactions/{interaction_id}/answer",
        json={"answer": "resume-me"},
    )
    assert answered["status"] == "answered"

    record = await wait_for_async(
        lambda: _resume_record(stack, interaction_id),
        deadline=10.0,
        message="the answered park never fired its resume continuation",
    )
    # The continuation ran its ANSWER branch, carrying the exact delivered answer.
    assert record["branch"] == "answer"
    assert record["value"] == json.dumps("resume-me")
    # The continuation was handed who answered: the answering caller's principal, never the
    # machinery's provenance.
    assert record["answered_by"], record
    assert not record["answered_by"].startswith("system:"), record
    # It fired in a DIFFERENT process than the park: the park ran on A, the answer door
    # (and thus the continuation) on B.
    assert record["pid"] != park_pid
    # It ran REBOUND to the park's STORED identity, the restricted key — never the root key that
    # answered, so this fails loudly if the rebind is dropped or the continuation fires under the
    # answerer's identity.
    assert record["identity"] == key_id, record


@pytest.mark.needs("setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1")
async def test_async_park_expiry_resumes(async_park_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    question = uniq("question")
    # Park with a short deadline under ``on_expiry="resume"`` and never answer: the expiry
    # reaper (pinned to 1s on this stack) claims the park once ``expiry_at`` passes and fires
    # the stored continuation with the expiry marker.
    frame = await _park(async_park_stack, question, expiry_seconds=2, on_expiry="resume")
    interaction_id = frame["interaction_id"]
    stored_identity = frame["stored_identity"]

    record = await wait_for_async(
        lambda: _resume_record(async_park_stack, interaction_id),
        deadline=15.0,
        message="the expired park never fired its resume continuation",
    )
    # The continuation ran its EXPIRY branch — the generic expired marker, not a real answer.
    assert record["branch"] == "expiry"
    assert record["value"] == "expired"
    # The reaper resolved the park: the continuation was handed the expiry's provenance.
    assert record["answered_by"] == "system:expiry", record
    # It ran REBOUND to the park's STORED identity — the expiry reaper binds none, so this fails
    # loudly if the rebind is dropped.
    assert record["identity"] == stored_identity

    # The reaper claimed the park at expiry, so a late answer through the door now finds
    # it already resolved and is refused (409) — the single-resolution guarantee.
    api_b = async_park_stack.api(port=async_park_stack.port_b)
    late = await api_b.request_raw(
        "POST",
        f"/api/interactions/{interaction_id}/answer",
        json={"answer": "too-late"},
    )
    assert late.status_code == 409, late.text
