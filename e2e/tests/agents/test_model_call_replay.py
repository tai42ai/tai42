"""Model calls recorded by one stack answer the same run on another, which makes none of its own.

Each stack is the agents profile with the two ``MODEL_REPLAY_*`` settings in its deployment env; the
stacks share nothing but the recordings directory."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import build_agents_stack
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.skipif(
        HarnessSettings().is_real("llm"),
        reason="scripted llm_stub is the 'llm' mock leg; the real leg runs under TAI_E2E_REAL",
    ),
    pytest.mark.needs(
        "helper:llm", "process", "files", "probe-tools", "setting:agent:tools_agent", "setting:MODEL_REPLAY_MODE"
    ),
]


async def test_a_recorded_run_replays_without_a_model_call_and_a_changed_input_is_refused(
    fresh_stack: Callable[..., TaiStack], llm_stub: LlmStub, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    recordings = tmp_path / "recordings"
    question = f"echo the payload back {uniq('ask')}"
    final = f"done {uniq('run')}"

    def boot(mode: str) -> TaiStack:
        return fresh_stack(
            build_agents_stack,
            resource_kwargs={"llm_base_url": llm_stub.base_url},
            env_overrides={"MODEL_REPLAY_MODE": mode, "MODEL_REPLAY_DIR": str(recordings)},
        )

    llm_stub.reset()
    llm_stub.script(
        [
            {"tool_call": {"name": "e2e_echo", "arguments": {"payload": uniq("echo")}}},
            {"content": final},
        ]
    )
    frames = await _run_agent(boot("record"), question)
    assert any(final in frame for frame in frames), f"the recorded run never delivered the scripted final: {frames}"
    assert len(llm_stub.requests) == 2, f"expected 2 LLM round-trips, saw {len(llm_stub.requests)}"
    recorded = sorted((recordings / "chat").iterdir())
    assert len(recorded) == 2, f"expected one recording per round-trip, found {recorded}"

    # The stub has no turn left, so a live call would fail the run as well as be counted.
    llm_stub.reset()
    replaying = boot("replay")
    frames = await _run_agent(replaying, question)
    assert any(final in frame for frame in frames), f"the replayed run never delivered the recorded final: {frames}"
    assert llm_stub.requests == [], "the replayed run called the model"

    frames = await _run_agent(replaying, f"{question} again")
    errors = [event for event in map(json.loads, frames) if event["type"] == "stream.error"]
    assert len(errors) == 1, f"the unrecorded call did not end the stream with one error: {frames}"
    assert "no recording for this call: kind chat, model 'gpt-4o-mini'" in errors[0]["message"]
    assert llm_stub.requests == [], "the unrecorded call reached the model"
    misses = list((recordings / "misses" / "chat").iterdir())
    assert len(misses) == 1, f"expected the refused request in one file, found {misses}"
    assert sorted((recordings / "chat").iterdir()) == recorded


async def _run_agent(stack: TaiStack, question: str) -> list[str]:
    """The ``data:`` frames of one ``tools_agent`` run over its streaming route."""
    url = f"{stack.origin(stack.port_a)}/api/agents/tools_agent/runs"
    body = {"user_message": {"content": question}, "tool_names": ["e2e_echo"]}
    async with httpx.AsyncClient(timeout=15.0) as client, client.stream("POST", url, json=body) as response:
        response.raise_for_status()
        return [line[len("data:") :].strip() async for line in response.aiter_lines() if line.startswith("data:")]
