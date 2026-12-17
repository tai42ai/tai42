"""The holds a set orders a session's acts with: the fake provider's held create, held sleep and held read, and the fake
kind's held call.

A held create, sleep or read is ordered by the image a template's script names
(``fake-switch/create-held[-after-<n>]:<tag>``, ``fake-switch/sleep-held:<tag>``,
``fake-switch/get-held-to-release:<tag>``): the provider marks the act held under its root and goes on once the set
releases the tag. A held call is ordered by the
script's ``hold_call`` and ``signal_dir``: the fake kind marks the first such call held in the set's directory and
goes on once the set releases it there. A set waits for each mark before it acts, so two acts are ordered by the hold,
never by a timed wait.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING
from tai42_e2e_fixtures.sandbox_switches import act_held, release_held, switch_image
from tai42_e2e_kinds.host_signals import CALL_RELEASE_FILE, HELD_CALL_FILE
from tai42_e2e_kinds.names import FAKE_KIND

#: How long a hold's mark is waited for.
HOLD_DEADLINE = 60.0


def held_create_image(uniq: Callable[[str], str], *, after: int) -> tuple[str, str]:
    """An image whose creates after the first ``after`` are held until released; the image and its tag."""
    tag = uniq("held").replace("_", "-")
    return switch_image(f"create-held-after-{after}", tag), tag


def held_sleep_image(uniq: Callable[[str], str]) -> tuple[str, str]:
    """An image whose sleeps are held, once the compute is down, until released; the image and its tag."""
    tag = uniq("held").replace("_", "-")
    return switch_image("sleep-held", tag), tag


def held_read_image(uniq: Callable[[str], str]) -> tuple[str, str]:
    """An image whose first read of ``HELD_TRANSFER_FILE`` is held until released; the image and its tag."""
    tag = uniq("held").replace("_", "-")
    return switch_image("get-held-to-release", tag), tag


def _root(stack: TaiStack) -> str:
    return stack.config.env[ROOT_SETTING]


def wait_for_held_act(stack: TaiStack, tag: str) -> None:
    """Return once the provider holds an act of ``tag``."""
    root = _root(stack)
    wait_for(lambda: act_held(root, tag) or None, deadline=HOLD_DEADLINE, message=f"no act of {tag} was held")


def release_held_act(stack: TaiStack, tag: str) -> None:
    """Let the provider's held act of ``tag`` and every later one go on."""
    release_held(_root(stack), tag)


def held_call_script(signal_dir: Path, call: str, **script: Any) -> dict[str, Any]:
    """A script holding the fake kind's first ``call`` until released through ``signal_dir``."""
    return {"hold_call": call, "signal_dir": str(signal_dir), **script}


def wait_for_held_call(signal_dir: Path, call: str) -> None:
    """Return once the fake kind holds its ``call``."""
    held = signal_dir / HELD_CALL_FILE

    def holding() -> bool | None:
        return True if held.is_file() and held.read_text(encoding="utf-8") == call else None

    wait_for(holding, deadline=HOLD_DEADLINE, message=f"the fake kind never held its {call}")


def release_held_call(signal_dir: Path) -> None:
    """Let the fake kind's held call go on."""
    (signal_dir / CALL_RELEASE_FILE).write_text("release", encoding="utf-8")


async def move_written_behind_a_held_input(
    stack: TaiStack, uniq: Callable[[str], str], signal_dir: Path, **script: Any
) -> tuple[ApiClient, str, asyncio.Future[dict[str, Any]]]:
    """A person's session whose input's execution is held in the engine's ``start``, a version move onto its template's
    second version written behind it; the person's client, the session and the input's pending answer."""
    api = person(stack, uniq)
    agent = await template(api, uniq, kind_settings=held_call_script(signal_dir, "start", **script))
    session_id = await opened(api, agent)
    await api.post(f"/api/agents/{agent}/versions", json={"kind": FAKE_KIND, "instructions": "v2"})
    # The input route waits on the holder for its answer, so it is sent beside the hold and read after it.
    sending = asyncio.ensure_future(api.post(f"/api/sessions/{session_id}/input", json={"text": "held"}))
    await asyncio.to_thread(wait_for_held_call, signal_dir, "start")
    moved = await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    assert moved["agent_version"] == 1
    return api, session_id, sending


__all__ = [
    "HOLD_DEADLINE",
    "held_call_script",
    "held_create_image",
    "held_read_image",
    "held_sleep_image",
    "move_written_behind_a_held_input",
    "release_held_act",
    "release_held_call",
    "wait_for_held_act",
    "wait_for_held_call",
]
