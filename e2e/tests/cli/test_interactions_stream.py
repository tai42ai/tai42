"""``tai interactions stream`` against the live stack: each event one JSON line, its ``id`` the place in the server's
stream a reader resumes from."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.pending_asks import pending_items
from tai42_e2e.sse import sse_frames
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import running_tai
from tai42_e2e.tool_runs import submit

pytestmark = pytest.mark.needs(
    "cli", "kind:identity", "kind:interactions", "kind:tool_runs", "setting:seeded-access-control"
)


async def _resumed_after(stack: TaiStack, event_id: str, count: int) -> list[str]:
    """The ids of the first ``count`` frames the stream sends a reader that resumes after ``event_id``."""
    url = f"{stack.origin(stack.port_a)}/api/interactions/stream"
    headers = {"Authorization": f"Bearer {stack.auth_token}", "Last-Event-ID": event_id}
    ids: list[str] = []
    async with httpx.AsyncClient(timeout=10.0) as client, client.stream("GET", url, headers=headers) as response:
        assert response.status_code == 200, (await response.aread()).decode()
        async for frame in sse_frames(response):
            if frame.startswith("id: "):
                ids.append(frame.splitlines()[0].removeprefix("id: "))
            if len(ids) == count:
                break
    return ids


async def test_the_json_line_carries_the_id_the_stream_resumes_after(
    cli_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    assert cli_stack.auth_token is not None
    api = cli_stack.api(port=cli_stack.port_a)
    question = uniq("question")
    with running_tai(
        cli_stack.origin(cli_stack.port_a), cli_stack.auth_token, tmp_path, "interactions", "stream", json_flag=True
    ) as tail:

        async def asked_while_open() -> bool:
            await submit(api, "ask", {"question": question})
            return question in tail.printed()

        # The stream replays nothing and the command prints no line at its start, so a question raised before it
        # is open is never printed: one is raised at each look until one is.
        await wait_for_async(
            asked_while_open, deadline=30.0, interval=1.0, message=lambda: f"no ask printed: {tail.printed()!r}"
        )
        added = json.loads(tail.printed().splitlines()[0])
        assert (added["event"], added["data"]["question"]) == ("interaction.add", question)
        interaction_id = added["data"]["interaction_id"]

        await api.post(f"/api/interactions/{interaction_id}/answer", json={"answer": "yes"})
        tail.wait_printed('"event": "interaction.answered"')
        lines = [json.loads(line) for line in tail.printed().splitlines()]
    (answered,) = [line for line in lines if line["event"] == "interaction.answered"]
    assert answered["data"]["interaction_id"] == interaction_id
    assert await _resumed_after(cli_stack, added["id"], len(lines) - 1) == [line["id"] for line in lines[1:]]

    for left in await pending_items(api):
        if left["question"] == question:
            await api.post(f"/api/interactions/{left['interaction_id']}/cancel")
