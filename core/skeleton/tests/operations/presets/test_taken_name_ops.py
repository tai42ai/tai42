"""Oracles for the refusal of a held preset name: create, rename and the validate dry run answer
it alike, in one order and with one text."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.errors import OperationError

from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError, ConflictError
from tai42_skeleton.operations import presets as preset_ops

from .conftest import _create, _manifest


def _quarantine(name: str) -> None:
    instance.app.preset_manager._quarantine[name] = "occupied"


# Each case: the held name, how it comes to be held, and the refusal every door answers.
_HELD: dict[str, tuple[str, Callable[[pytest.MonkeyPatch], None], type[OperationError], str]] = {
    "quarantined": (
        "qname",
        lambda _mp: _quarantine("qname"),
        ConflictError,
        "a quarantined preset 'qname' exists — delete the quarantined record first",
    ),
    "quarantined over a live tool": (
        "echo",
        lambda _mp: _quarantine("echo"),
        ConflictError,
        "a quarantined preset 'echo' exists — delete the quarantined record first",
    ),
    "a live tool": ("echo", lambda _mp: None, ConflictError, "preset name 'echo' collides with an existing tool"),
    "an agent tool name": (
        "agentic",
        lambda mp: mp.setattr(preset_ops, "_agent_tool_names", lambda: {"agentic"}),
        BadRequestError,
        "preset name 'agentic' collides with an agent tool name",
    ),
}


async def _create_named(name: str) -> None:
    await _create(name)


async def _rename_to(name: str) -> None:
    await _create("src")
    await preset_ops.rename_preset("src", name)


async def _validate_named(name: str) -> Any:
    return await preset_ops.validate_preset(name=name, base_tool="weather")


_DOORS: dict[str, Callable[[str], Awaitable[Any]]] = {
    "create": _create_named,
    "rename": _rename_to,
    "validate": _validate_named,
}


@pytest.mark.parametrize("door", list(_DOORS))
@pytest.mark.parametrize("held", list(_HELD))
def test_a_held_name_is_refused_alike_at_create_rename_and_validate(
    versioning_pg, monkeypatch: pytest.MonkeyPatch, held: str, door: str
) -> None:
    name, hold, error, text = _HELD[held]

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            hold(monkeypatch)
            if door == "validate":
                assert await _DOORS[door](name) == {"valid": False, "error": text}
            else:
                with pytest.raises(error) as caught:
                    await _DOORS[door](name)
                assert type(caught.value) is error
                assert caught.value.message == text

    asyncio.run(run())


@pytest.mark.parametrize("door", ["create", "rename"])
def test_a_name_of_a_registered_preset_is_refused_alike_at_create_and_rename(versioning_pg, door: str) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("dup")
            with pytest.raises(ConflictError) as caught:
                await _DOORS[door]("dup")
            assert caught.value.message == "preset 'dup' already exists"

    asyncio.run(run())
