"""What a call carries to the code, and the code's calls back into the platform."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from tai42_kit.time_testing import park_until

from ._runner import PlatformError, serving

_READS = """
    import os
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from tai42_code_tool import connections, variables

    def reads() -> dict:
        return {
            "connections": {key: [given.access_token, given.fields] for key, given in connections.items()},
            "variables": dict(variables),
        }

    def in_a_thread(name: str) -> str:
        with ThreadPoolExecutor() as pool:
            return pool.submit(lambda: variables[name]).result()

    def environment() -> str:
        return repr(dict(os.environ))
"""


async def test_the_code_reads_what_its_call_carries_and_no_other(tmp_path: Path) -> None:
    async with serving(tmp_path, _READS) as runner:
        carried: dict[str, Any] = {
            "connections": {"mail": {"access_token": "the-token"}, "store": {"fields": {"key": "the-field"}}},
            "variables": {"API_KEY": "the-value"},
        }
        given = (await runner.call("reads", **carried))["structuredContent"]
        assert given == {
            "connections": {"mail": ["the-token", {}], "store": [None, {"key": "the-field"}]},
            "variables": {"API_KEY": "the-value"},
        }
        assert await runner.value("in_a_thread", {"name": "API_KEY"}, **carried) == "the-value"
        assert (await runner.error("in_a_thread", {"name": "OTHER"}, **carried)).startswith(
            "KeyError: 'OTHER' (tool.py"
        )
        environment = await runner.value("environment", **carried)
        assert not [value for value in ("the-token", "the-field", "the-value") if value in environment]
        assert (await runner.call("reads"))["structuredContent"] == {"connections": {}, "variables": {}}


_CALLS = """
    from concurrent.futures import ThreadPoolExecutor
    from datetime import date
    from tai42_code_tool import ToolError, call

    def asks(name: str, value=None):
        return {"answer": call(name, name=value)}

    def catches(name: str) -> str:
        try:
            call(name)
        except ToolError as refused:
            return f"caught {refused}"

    def fans_out() -> list[int]:
        with ThreadPoolExecutor(3) as pool:
            return list(pool.map(lambda number: call("together", number=number), range(3)))

    async def asks_waiting(name: str) -> str:
        return call(name)

    def sends_a_date():
        call("a", day=date(2026, 1, 1))

    def forgets():
        ThreadPoolExecutor().submit(call, "never")
        call("first")
        return "done"

    def dies():
        import os
        ThreadPoolExecutor().submit(call, "never")
        call("first")
        os._exit(1)
"""


async def test_a_call_back_answers_the_function(tmp_path: Path) -> None:
    asked: list[dict[str, Any]] = []

    async def platform(params: dict[str, Any]) -> Any:
        asked.append(params)
        return {"name": params["arguments"].get("name"), "none": None}

    async with serving(tmp_path, _CALLS, platform=platform) as runner:
        answer = await runner.call("asks", {"name": "web__fetch", "value": "é\n"}, call="id-1")
        assert answer["structuredContent"] == {"answer": {"name": "é\n", "none": None}}
        assert asked == [{"name": "web__fetch", "arguments": {"name": "é\n"}, "call": "id-1"}]
        await runner.call("asks", {"name": "web__fetch"}, call="id-2")
        assert asked[1] == {"name": "web__fetch", "arguments": {"name": None}, "call": "id-2"}


async def test_a_result_of_none_is_none(tmp_path: Path) -> None:
    async def platform(params: dict[str, Any]) -> None:
        return None

    async with serving(tmp_path, _CALLS, platform=platform) as runner:
        assert (await runner.call("asks", {"name": "a"}))["structuredContent"] == {"answer": None}


async def test_a_refused_call_back_raises_the_platforms_text(tmp_path: Path) -> None:
    async def platform(params: dict[str, Any]) -> Any:
        raise PlatformError("404 unknown tool: a\nsecond line")

    async with serving(tmp_path, _CALLS, platform=platform) as runner:
        text = "404 unknown tool: a\nsecond line"
        assert await runner.value("catches", {"name": "a"}) == f"caught {text}"
        assert await runner.error("asks", {"name": "a"}) == f"ToolError: {text} (tool.py line 7 in asks)"
        assert (
            await runner.error("asks_waiting", {"name": "a"}) == f"ToolError: {text} (tool.py line 20 in asks_waiting)"
        )


async def test_an_argument_json_cannot_hold_fails_where_it_is_given(tmp_path: Path) -> None:
    async with serving(tmp_path, _CALLS) as runner:
        text = await runner.error("sends_a_date")
        assert text == "TypeError: Object of type date is not JSON serializable (tool.py line 23 in sends_a_date)"


async def test_calls_back_of_one_call_and_of_two_run_side_by_side(tmp_path: Path) -> None:
    arrived = asyncio.Event()
    calls: list[str] = []

    async def platform(params: dict[str, Any]) -> Any:
        calls.append(params["call"])
        if len(calls) == 6:
            arrived.set()
        await park_until(arrived)
        return params["arguments"]["number"]

    async with serving(tmp_path, _CALLS, platform=platform) as runner:
        answers = await asyncio.gather(runner.value("fans_out", call="one"), runner.value("fans_out", call="two"))
        assert answers == [[0, 1, 2], [0, 1, 2]]
        assert sorted(calls) == ["one"] * 3 + ["two"] * 3


async def test_a_call_back_may_call_the_same_code_tool(tmp_path: Path) -> None:
    async def platform(params: dict[str, Any]) -> Any:
        return await runner.value("asks_waiting", {"name": "end"}) if params["name"] == "self" else "inner"

    async with serving(tmp_path, _CALLS, platform=platform) as runner:
        assert (await runner.call("asks", {"name": "self"}))["structuredContent"] == {"answer": "inner"}


async def test_a_call_ends_with_a_call_back_unanswered(tmp_path: Path) -> None:
    async def platform(params: dict[str, Any]) -> Any:
        return await asyncio.Event().wait() if params["name"] == "never" else 1

    async with serving(tmp_path, _CALLS, platform=platform) as runner:
        assert (await runner.call("forgets"))["content"][0]["text"] == "done"
        assert await runner.error("dies") == "dies ended before it answered"
        assert (await runner.call("asks", {"name": "a"}))["structuredContent"] == {"answer": 1}


async def test_a_call_back_past_the_deadline_ends_with_its_call(tmp_path: Path) -> None:
    async def platform(params: dict[str, Any]) -> Any:
        await asyncio.Event().wait()

    async with serving(tmp_path, _CALLS, platform=platform) as runner:
        ended = await runner.error("asks", {"name": "a"}, call_seconds=1)
        assert ended == "asks did not finish within 1 s and was ended"
