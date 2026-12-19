"""Model calls recorded by one stack answer the same call on another, which makes none of its own.

Each stack is the model-call profile on the memory store with the two ``MODEL_REPLAY_*`` settings in its deployment
env; the stacks share nothing but the recordings directory."""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from tai42_e2e import Infra, StackResources
from tai42_e2e.booting import boot_seeded_stack, connector_keys
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import build_model_call_memory_stack
from tai42_e2e.seeding import seed_bootstrap_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import StackConfig
from tai42_e2e.variants import Variants

from ._model_call_support import SCRIPTED_MODEL, streamed, text_input

pytestmark = [
    SCRIPTED_MODEL,
    pytest.mark.needs("helper:llm", "process", "files", "probe-tools", "setting:MODEL_REPLAY_MODE"),
]


def _replaying(mode: str, recordings: Path) -> Callable[[StackResources, Variants], StackConfig]:
    """The model-call memory profile with its model calls recorded or replayed in ``recordings``."""

    def build(res: StackResources, variants: Variants) -> StackConfig:
        config = build_model_call_memory_stack(res, variants)
        return replace(config, env={**config.env, "MODEL_REPLAY_MODE": mode, "MODEL_REPLAY_DIR": str(recordings)})

    return build


@contextmanager
def _booted(infra: Infra, root: Path, mode: str, recordings: Path, llm_stub: LlmStub) -> Iterator[TaiStack]:
    with boot_seeded_stack(
        infra,
        root,
        _replaying(mode, recordings),
        functools.partial(seed_bootstrap_key, infra),
        resource_kwargs={"llm_base_url": llm_stub.base_url, **connector_keys()},
    ) as (stack, _):
        yield stack


async def test_a_recorded_call_replays_without_a_model_call_and_a_changed_input_is_refused(
    infra: Infra, llm_stub: LlmStub, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    recordings = tmp_path / "recordings"
    question = f"echo the payload back {uniq('ask')}"
    final = f"done {uniq('run')}"
    body = {"input": text_input(question), "tools": ["e2e_echo"]}

    llm_stub.reset()
    llm_stub.script(
        [
            {"tool_call": {"name": "e2e_echo", "arguments": {"payload": uniq("echo")}}},
            {"content": final},
        ]
    )
    with _booted(infra, tmp_path / "recording", "record", recordings, llm_stub) as recording:
        frames = await streamed(recording.api(), body)
    assert frames[-1] == ("result", {**frames[-1][1], "answer": final}), frames
    assert len(llm_stub.requests) == 2, f"expected 2 model requests, saw {len(llm_stub.requests)}"
    recorded = sorted((recordings / "chat").iterdir())
    assert len(recorded) == 2, f"expected one recording per request, found {recorded}"

    # The stub has no turn left, so a live call would fail the call as well as be counted.
    llm_stub.reset()
    with _booted(infra, tmp_path / "replaying", "replay", recordings, llm_stub) as replaying:
        frames = await streamed(replaying.api(), body)
        assert frames[-1] == ("result", {**frames[-1][1], "answer": final}), frames
        assert llm_stub.requests == [], "the replayed call called the model"

        frames = await streamed(replaying.api(), {**body, "input": text_input(f"{question} again")})
    name, error = frames[-1]
    assert name == "error", frames
    assert "no recording for this call: kind chat, model 'gpt-4o-mini'" in error["message"]
    assert llm_stub.requests == [], "the unrecorded call reached the model"
    misses = list((recordings / "misses" / "chat").iterdir())
    assert len(misses) == 1, f"expected the refused request in one file, found {misses}"
    assert sorted((recordings / "chat").iterdir()) == recorded
