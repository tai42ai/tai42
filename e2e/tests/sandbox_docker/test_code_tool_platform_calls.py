"""A code tool's calls into the platform's tools, on the real docker provider with the published command image:

- a call answers the tool's own result, structured, as text or as content, and a refused one raises the platform's text;
- it runs as the key of the owner's the tool names, whoever calls the tool, an administrator among them, and as nobody
  where the tool names none, the key is gone or minted again, or the tool changed hands;
- a function calls its own tool, another code tool, and several at once;
- a call is a run of its own at the ``code`` door and an entry on the row of the run that carries it, naming the owner
  where another called;
- a call left running when its carrier ends is ended; a question it asks waits for the owner; a run that parks is
  refused and its question withdrawn;
- a call back is timed beside a direct call of the same tool, and a chain of three, each figure a property of the case
  in the run's report.
"""

from __future__ import annotations

import asyncio
import functools
import json
import re
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tai42_e2e.pending_asks import find_pending, is_pending, left_the_inbox
from tai42_e2e.principals import PRINCIPALS_PATH
from tai42_e2e.probe_records import first_record
from tai42_e2e.runs_index import listed
from tai42_e2e.seeding import ROOT_OWNER_ID, SeededKey, remint_key, seed_another_key
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_as
from tai42_e2e.topology import Infra
from tai42_e2e.waiting import wait_for_async

from ._code_tool_support import CodeTool, connect, definition_of, edit, make_code_tool, medians_in_turns, record_figures
from ._command_support import Move, api_of, ask, booted_docker_command_stack, call_refusal, kept, transferred

pytestmark = [
    pytest.mark.needs(
        "kind:connectors",
        "kind:identity",
        "kind:interactions",
        "mutable",
        "store",
        "topology:replicas",
        "process",
        "probe-tools",
        "helper:docker-engine",
    ),
    pytest.mark.timeout(900),
]

_CALLER = """
import threading
import time
from pathlib import Path
from typing import Any

from tai42_code_tool import ToolError, call


def run(called: str, arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        return {"answer": call(called, **arguments)}
    except ToolError as refused:
        return {"refused": str(refused)}


def run_uncaught(called: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"answer": call(called, **arguments)}


def run_at_once(calls: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    answers: list[Any] = [None] * len(calls)

    def answer(place: int, called: str, arguments: dict[str, Any]) -> None:
        answers[place] = call(called, **arguments)

    threads = [threading.Thread(target=answer, args=(place, *each)) for place, each in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {"answers": answers}


def leave(called: str, arguments: dict[str, Any], released: str) -> dict[str, bool]:
    threading.Thread(target=call, args=(called,), kwargs=arguments, daemon=True).start()
    while not Path(released).exists():
        time.sleep(0.1)
    return {"left": True}


def release(released: str) -> dict[str, bool]:
    Path(released).touch()
    return {"released": True}


def meet(mine: str, theirs: str) -> dict[str, bool]:
    Path(mine).touch()
    ends = time.monotonic() + 60
    while not Path(theirs).exists():
        if time.monotonic() > ends:
            return {"met": False}
        time.sleep(0.1)
    return {"met": True}


def chain(called: str, depth: int) -> dict[str, int]:
    return {"ended_at": depth} if depth == 0 else call(called, called=called, depth=depth - 1)


def nothing() -> None:
    return None
"""

_UNBOUND = "the code door's identity cannot be bound: "

_TIMED_CALLS = 10


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from booted_docker_command_stack(infra, tmp_path_factory.mktemp("code-calls"))


# -- helpers ---------------------------------------------------------------------------------------


def _root(stack: TaiStack) -> SeededKey:
    return SeededKey(owner_id=ROOT_OWNER_ID, key_id=ROOT_OWNER_ID, token=str(stack.auth_token))


async def _caller_tool(stack: TaiStack, uniq: Callable[[str], str], owner: SeededKey, **fields: Any) -> CodeTool:
    """A code tool of ``owner``'s whose functions call the platform as ``owner``'s key, unless ``fields`` say other."""
    return await make_code_tool(stack, uniq, owner, definition_of(_CALLER), **{"runs_as": owner.key_id, **fields})


async def _run(stack: TaiStack, tool: CodeTool, caller: SeededKey, asked: str, **arguments: Any) -> dict[str, Any]:
    """What the code read of its call of ``asked``: its ``answer``, or the text it was ``refused`` with."""
    return await ask(stack, tool.served("run"), caller.token, called=asked, arguments=arguments)


async def _ended_rows(stack: TaiStack, reader: SeededKey, tool: str, count: int) -> list[dict[str, Any]]:
    """The ``count`` rows of runs of ``tool`` that ``reader`` lists, once each has ended."""

    async def ended() -> list[dict[str, Any]] | None:
        rows = [row for row in await listed(api_of(stack, reader)) if row.get("tool") == tool]
        return rows if len(rows) == count and all(row["endedAt"] for row in rows) else None

    return await wait_for_async(ended, deadline=30.0, message=f"{count} ended runs of {tool} never listed")


# -- what a call answers ---------------------------------------------------------------------------


async def test_a_call_answers_the_tool_s_own_result_or_raises_the_platform_s_text(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, owner)
    run = functools.partial(_run, stack, tool, owner)

    assert await run("e2e_echo", payload="plain text") == {"answer": "plain text"}
    payload = {"words": ["one", "two"], "count": 2}
    assert await run("e2e_typed_echo", payload=payload) == {"answer": payload}
    assert await run(tool.served("nothing")) == {"answer": None}
    image = (await run("e2e_media_result", form="image"))["answer"]
    assert image["type"] == "image", image
    several = (await run("e2e_media_result", form="image-and-link"))["answer"]
    assert [block["type"] for block in several] == ["image", "resource_link"], several

    assert await run("e2e_fail", message="not this time") == {"refused": "not this time"}
    unknown = uniq("no_tool")
    assert await run(unknown) == {"refused": f"unknown tool: {unknown}"}


async def test_an_uncaught_refusal_fails_the_function_as_its_own_exceptions_do(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, owner)

    refusal = await call_refusal(
        stack, tool.served("run_uncaught"), owner.token, called="e2e_fail", arguments={"message": "not this time"}
    )

    lines = definition_of(_CALLER)["code"].splitlines()
    line = next(number for number, text in enumerate(lines, 1) if text.startswith("def run_uncaught(")) + 1
    assert f"ToolError: not this time (tool.py line {line} in run_uncaught)" in refusal, refusal


async def test_a_function_calls_its_own_tool_another_code_tool_and_several_at_once(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    tool, other = [await _caller_tool(stack, uniq, owner) for _ in range(2)]

    chained = await ask(stack, tool.served("chain"), owner.token, called=tool.served("chain"), depth=3)
    assert chained == {"ended_at": 0}
    assert await _run(stack, tool, owner, other.served("chain"), called=tool.served("chain"), depth=1) == {
        "answer": {"ended_at": 0}
    }

    # Each of the two waits for what the other writes, so one after the other neither would meet.
    meeting = [
        (tool.served("meet"), {"mine": mine, "theirs": theirs}) for mine, theirs in (("one", "two"), ("two", "one"))
    ]
    met = await ask(stack, tool.served("run_at_once"), owner.token, calls=meeting)
    assert met == {"answers": [{"met": True}, {"met": True}]}


# -- as whom a call runs ---------------------------------------------------------------------------


async def test_a_call_runs_as_its_owner_s_key_whoever_calls_and_an_administrator_lends_it_nothing(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee, administrator = person_key(stack, uniq), person_key(stack, uniq), _root(stack)
    tool = await _caller_tool(stack, uniq, owner, sharees=[sharee, administrator])

    for caller in (owner, sharee, administrator):
        observed = (await _run(stack, tool, caller, "e2e_door_context", record_key=uniq("called")))["answer"]
        assert (observed["door"], observed["principal"], observed["identity"]) == ("code", owner.owner_id, owner.key_id)

    assert not (await call_as(stack, administrator.token, "e2e_fenced_probe")).is_error
    for caller in (owner, administrator):
        assert await _run(stack, tool, caller, "e2e_fenced_probe") == {
            "refused": "tool 'e2e_fenced_probe' is fenced and may be run only by an administrator"
        }


async def test_a_call_with_no_key_or_one_that_no_longer_stands_is_refused_and_the_tool_runs_on(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, owner, runs_as=None)
    echo = functools.partial(_run, stack, tool, owner, "e2e_echo", payload="called")
    assert await echo() == {"refused": f"{_UNBOUND}it names no key"}

    reminted, revoked = [
        seed_another_key(stack.infra, stack.resources, owner, key_id=uniq("called-as")) for _ in range(2)
    ]
    await edit(stack, owner, tool, runs_as=reminted.key_id)
    assert await echo() == {"answer": "called"}
    remint_key(stack.infra, stack.resources, reminted)
    assert await echo() == {"refused": f"{_UNBOUND}its key no longer matches the bound identity"}

    await edit(stack, owner, tool, runs_as=revoked.key_id)
    assert await echo() == {"answer": "called"}
    await stack.api().delete(f"/api/auth/api-keys/{revoked.key_id}")
    assert await echo() == {"refused": f"{_UNBOUND}runs_as names a key the owner does not hold"}


@pytest.mark.parametrize("move", [transferred, kept], ids=["transfer", "keep"])
async def test_a_moved_tool_calls_as_nobody_until_its_new_owner_names_a_key(
    stack: TaiStack, uniq: Callable[[str], str], move: Move
) -> None:
    former = person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, former)

    owner = await move(stack, former, [("connectors", tool.id)], person_key(stack, uniq))
    await connect(stack, tool, owner)

    assert (await api_of(stack, owner).get(tool.path))["source"]["runs_as"] is None
    refused = {"refused": f"{_UNBOUND}it names no key"}
    assert await _run(stack, tool, owner, "e2e_echo", payload="called") == refused
    await edit(stack, owner, tool, runs_as=owner.key_id)
    assert await _run(stack, tool, owner, "e2e_echo", payload="called") == {"answer": "called"}


# -- the rows of a call ----------------------------------------------------------------------------


async def test_a_call_is_a_run_of_its_own_and_an_entry_on_the_run_that_carries_it(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee, owner_name = person_key(stack, uniq), person_key(stack, uniq), uniq("Owner")
    await stack.api().put(f"{PRINCIPALS_PATH}/{owner.owner_id}", json={"display_name": owner_name})
    tool = await _caller_tool(stack, uniq, owner, sharees=[sharee])
    for caller in (owner, sharee):
        await _run(stack, tool, caller, "e2e_echo", payload="called")
    await _run(stack, tool, sharee, "e2e_fail", message="not this time")

    for row in await _ended_rows(stack, owner, "e2e_echo", 2):
        assert (row["door"], row["outcome"]) == ("code", "success"), row
        assert (row["principal"], row["key"]) == (owner.owner_id, owner.key_id), row
    (failed,) = await _ended_rows(stack, owner, "e2e_fail", 1)
    assert (failed["door"], failed["outcome"]) == ("code", "error"), failed
    assert all(row.get("door") != "code" for row in await listed(api_of(stack, sharee)))

    (carrying,) = await _ended_rows(stack, owner, tool.served("run"), 1)
    (entry,) = carrying["calls"]
    assert (carrying["principal"], entry["name"], entry["ok"]) == (owner.owner_id, "e2e_echo", True), carrying
    # The row's reader knows who called: only another's name is written.
    assert "principal" not in entry, entry

    entries = {}
    for row in await _ended_rows(stack, sharee, tool.served("run"), 2):
        assert (row["door"], row["principal"], row["outcome"]) == ("mcp", sharee.owner_id, "success"), row
        (entry,) = row["calls"]
        assert entry["principal"] == owner_name, entry
        entries[entry["name"]] = entry
    assert (entries["e2e_echo"]["ok"], entries["e2e_echo"]["result"]) == (True, "called"), entries
    assert (entries["e2e_fail"]["ok"], entries["e2e_fail"]["error"]) == (False, "not this time"), entries


# -- how long a call lives -------------------------------------------------------------------------


async def test_a_call_left_running_ends_with_the_call_that_carries_it(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, owner)
    key, released = uniq("left"), uniq("released")

    leaving = asyncio.create_task(
        ask(
            stack,
            tool.served("leave"),
            owner.token,
            called="e2e_hold_until_released",
            arguments={"key": key},
            released=released,
        )
    )
    await first_record(stack, key, deadline=60.0, message="the call left running never started")
    await ask(stack, tool.served("release"), owner.token, released=released)

    assert await leaving == {"left": True}
    (left,) = await _ended_rows(stack, owner, "e2e_hold_until_released", 1)
    assert (left["door"], left["outcome"]) == ("code", "aborted"), left
    (carrying,) = await _ended_rows(stack, owner, tool.served("leave"), 1)
    (entry,) = carrying["calls"]
    assert (carrying["outcome"], entry["name"], entry["ok"]) == ("success", "e2e_hold_until_released", False), carrying
    assert re.fullmatch(r"call [0-9a-f]{32} is not in flight", entry["error"]), entry


async def test_a_question_a_call_asks_waits_for_the_owner_whoever_called(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, owner, sharees=[sharee])
    question = uniq("which-region")

    asking = asyncio.create_task(_run(stack, tool, sharee, "ask", question=question))
    pending = await find_pending(stack, stack.port_a, owner.token, question, deadline=60.0)
    assert not await is_pending(stack, stack.port_a, sharee.token, question)
    await api_of(stack, owner).post(f"/api/interactions/{pending['interaction_id']}/answer", json={"answer": "north"})

    assert (await asking)["answer"]["answer"] == "north"


async def test_a_run_that_parks_is_refused_and_its_question_withdrawn_and_the_function_runs_on(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, owner)
    key = uniq("parked")

    parked = await _run(
        stack, tool, owner, "e2e_schedule_park", question=uniq("resumed"), expiry_seconds=600, record_key=key
    )

    paused = "e2e_schedule_park paused: a code tool's call is not resumed"
    assert parked == {"refused": paused}
    (record,) = [json.loads(raw) for raw in stack.records(key)]
    assert record["identity"] == owner.key_id, record
    await left_the_inbox(api_of(stack, owner), record["interaction_id"])
    (carrying,) = await _ended_rows(stack, owner, tool.served("run"), 1)
    (entry,) = carrying["calls"]
    assert (carrying["outcome"], entry["ok"], entry["error"]) == ("success", False, paused), carrying


# -- what a call back costs ------------------------------------------------------------------------


async def test_a_call_back_is_timed_beside_a_direct_call_and_a_chain_of_three(
    stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    owner = person_key(stack, uniq)
    tool = await _caller_tool(stack, uniq, owner)
    chain = tool.served("chain")
    # The first call starts the process; the figures are of the calls after it.
    await _run(stack, tool, owner, "e2e_echo", payload="called")
    acts = {
        "direct_call": functools.partial(call_as, stack, owner.token, "e2e_echo", {"payload": "called"}),
        "call_with_no_call_back": functools.partial(ask, stack, chain, owner.token, called=chain, depth=0),
        "call_back": functools.partial(_run, stack, tool, owner, "e2e_echo", payload="called"),
        "chain_of_three": functools.partial(ask, stack, chain, owner.token, called=chain, depth=3),
    }
    record_figures(record_property, await medians_in_turns(acts, _TIMED_CALLS))
