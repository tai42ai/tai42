"""The activation cascades at the preset doors: every door that changes an existing preset's active
version calls its base tool's cascades once, after the version is active, bound and fanned out, and
carries the lines they return as ``notes``."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.presets import fanout
from tai42_skeleton.operations.presets.activation import ActivationNotAnnouncedError

from .conftest import _create, _manifest


async def _save(name: str, **over: Any) -> dict[str, Any]:
    return await preset_ops.save_version(
        name=name,
        fixed_kwargs=over.get("fixed_kwargs"),
        extensions=None,
        output_schema=None,
        output_schema_provided=False,
        description=over.get("description"),
    )


async def _rollback(name: str, version: int) -> dict[str, Any]:
    return await preset_ops.rollback_preset(name=name, version=version)


class _Recorder:
    """A cascade that records, per call, the name, the active body's units and the live tool's units."""

    def __init__(self, *lines: str) -> None:
        self.lines = lines
        self.calls: list[tuple[str, Any, Any]] = []

    async def __call__(self, name: str) -> Sequence[str]:
        body = await tai42_app.presets.store.get_active_body(name)
        live = instance.app.preset_manager.baked_kwargs(name)
        self.calls.append((name, body.fixed_kwargs.get("units"), live.get("units")))
        return self.lines


def test_a_save_and_a_rollback_announce_once_and_carry_the_lines(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            cascade = _Recorder("first line")
            other = _Recorder("not this one")
            tai42_app.presets.register_activation_cascade("weather", cascade)
            tai42_app.presets.register_activation_cascade("echo", other)

            await _create("p", fixed_kwargs={"units": "v1"})
            assert cascade.calls == []

            saved = await _save("p", fixed_kwargs={"units": "v2"})
            assert cascade.calls == [("p", "v2", "v2")]
            assert saved["notes"] == ["first line"]

            rolled = await _rollback("p", 1)
            assert cascade.calls[1:] == [("p", "v1", "v1")]
            assert rolled["notes"] == ["first line"]

            again = await _rollback("p", 1)
            assert cascade.calls[2:] == [("p", "v1", "v1")]
            assert again["notes"] == ["first line"]
            assert other.calls == []

    asyncio.run(run())


def test_a_door_with_no_cascade_carries_no_line(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", fixed_kwargs={"units": "v1"})
            assert (await _save("p", fixed_kwargs={"units": "v2"}))["notes"] == []
            assert (await _rollback("p", 1))["notes"] == []

    asyncio.run(run())


def test_the_lines_stand_in_registration_order_as_each_cascade_wrote_them(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            tai42_app.presets.register_activation_cascade("weather", _Recorder("b  line", "a line"))
            tai42_app.presets.register_activation_cascade("weather", _Recorder())
            tai42_app.presets.register_activation_cascade("weather", _Recorder("last"))
            await _create("p")
            saved = await _save("p", fixed_kwargs={"units": "v2"})
            assert saved["notes"] == ["b  line", "a line", "last"]

    asyncio.run(run())


def test_the_fleet_is_told_before_the_cascades_run(versioning_pg, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    fanned_out = fanout._fanout_reload

    async def _fanout(*args: Any) -> Any:
        events.append("fan-out")
        return await fanned_out(*args)

    async def _cascade(_name: str) -> Sequence[str]:
        events.append("cascade")
        return []

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            monkeypatch.setattr(fanout, "_fanout_reload", _fanout)
            tai42_app.presets.register_activation_cascade("weather", _cascade)
            await _save("p", fixed_kwargs={"units": "v2"})
            await _rollback("p", 1)
            assert events == ["fan-out", "cascade", "fan-out", "cascade"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "refusal", [RuntimeError("the records are locked"), preset_ops.BadRequestError("the records are locked")]
)
def test_a_raising_cascade_is_an_owed_completion_and_the_version_stands(versioning_pg, refusal: Exception) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            store = instance.app.presets.store
            down = [True]

            async def _cascade(_name: str) -> Sequence[str]:
                if down[0]:
                    raise refusal
                return ["done now"]

            second = _Recorder("second")
            tai42_app.presets.register_activation_cascade("weather", _cascade)
            tai42_app.presets.register_activation_cascade("weather", second)
            await _create("p", fixed_kwargs={"units": "v1"})

            with pytest.raises(ActivationNotAnnouncedError) as raised:
                await _save("p", fixed_kwargs={"units": "v2"})
            assert str(raised.value) == (
                "preset 'p' stands at version 2; its activation cascades, which a rollback to version 2 or a "
                "new saved version runs again, did not all run through: the records are locked"
            )
            assert raised.value.status == 503
            assert raised.value.extra == {"completion_owed": True}
            assert raised.value.__cause__ is refusal
            assert (await store.get_preset("p")).active_version == 2
            assert instance.app.preset_manager.baked_kwargs("p") == {"units": "v2"}
            assert second.calls == []

            down[0] = False
            assert (await _rollback("p", 2))["notes"] == ["done now", "second"]

            down[0] = True
            with pytest.raises(ActivationNotAnnouncedError, match="preset 'p' stands at version 1; "):
                await _rollback("p", 1)
            assert (await store.get_preset("p")).active_version == 1

    asyncio.run(run())


def test_an_activation_the_platform_takes_back_is_not_announced(versioning_pg, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            cascade = _Recorder("first line")
            tai42_app.presets.register_activation_cascade("weather", cascade)
            await _create("p", fixed_kwargs={"units": "v1"})
            await _save("p", fixed_kwargs={"units": "v2"})
            cascade.calls.clear()

            async def _reload(_name: str) -> None:
                raise RuntimeError("cannot bind")

            monkeypatch.setattr(instance.app.preset_manager, "reload", _reload)
            with pytest.raises(RuntimeError, match="cannot bind"):
                await _save("p", fixed_kwargs={"units": "v3"})
            with pytest.raises(RuntimeError, match="cannot bind"):
                await _rollback("p", 1)
            assert cascade.calls == []
            assert (await instance.app.presets.store.get_preset("p")).active_version == 2

    asyncio.run(run())


def test_the_in_process_save_announces_once_and_carries_the_lines(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            cascade = _Recorder("first line")
            tai42_app.presets.register_activation_cascade("weather", cascade)
            await _create("p", fixed_kwargs={"units": "v1"})
            row = await instance.app.presets.save_version("p", fixed_kwargs={"units": "v2"})
            assert row["notes"] == ["first line"]
            assert cascade.calls == [("p", "v2", "v2")]

    asyncio.run(run())


def test_a_restart_of_the_app_drops_the_cascades(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            tai42_app.presets.register_activation_cascade("weather", _Recorder())
            assert len(instance.app.presets.activation_cascades("weather")) == 1
        async with instance.app.app_context(_manifest()):
            assert instance.app.presets.activation_cascades("weather") == []

    asyncio.run(run())
