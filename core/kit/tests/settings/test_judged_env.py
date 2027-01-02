"""An env judged in a block is the whole env every settings construction inside it reads; the process's is untouched."""

import asyncio
import os
import threading
from collections.abc import Mapping
from typing import ClassVar

import pytest
from pydantic import AliasChoices, Field
from pydantic_settings import SettingsConfigDict

from tai42_kit.settings import DefaultNamespaceMixin, TaiBaseSettings, judged_settings_env, settings_env
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking


class _Part(TaiBaseSettings):
    registry_exclude: ClassVar[bool] = True
    model_config = SettingsConfigDict(env_prefix="JUDGED_PART_")

    size: int = 0


class _Sample(TaiBaseSettings):
    registry_exclude: ClassVar[bool] = True
    model_config = SettingsConfigDict(env_prefix="JUDGED_", env_nested_delimiter="__")

    name: str = "unset"
    size: int = 0
    limits: dict[str, int] = Field(default_factory=dict)
    aliased: str = Field(default="unset", validation_alias=AliasChoices("JUDGED_FIRST", "JUDGED_SECOND"))
    part: _Part = Field(default_factory=_Part)


class _Store(DefaultNamespaceMixin, TaiBaseSettings):
    registry_exclude: ClassVar[bool] = True
    model_config = SettingsConfigDict(env_prefix="JUDGED_STORE_")
    tai_default_fields: ClassVar[Mapping[str, str]] = {"host": "judged_host"}

    host: str = "unset"


@pytest.fixture(autouse=True)
def _process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JUDGED_NAME", "from-process")
    monkeypatch.setenv("JUDGED_SIZE", "3")


def test_a_construction_inside_the_block_reads_the_judged_env_alone() -> None:
    with judged_settings_env({"JUDGED_NAME": "judged"}):
        judged = _Sample()

    assert (judged.name, judged.size) == ("judged", 0)


def test_the_process_env_is_the_same_inside_the_block_and_after_it() -> None:
    before = dict(os.environ)

    with judged_settings_env({"JUDGED_NAME": "judged"}):
        assert dict(os.environ) == before
        assert settings_env() == {"JUDGED_NAME": "judged"}

    assert dict(os.environ) == before
    assert settings_env() is os.environ
    assert _Sample().name == "from-process"


def test_the_judged_env_is_read_as_the_process_env_is() -> None:
    env = {
        "judged_name": "lower",
        "JUDGED_SIZE": "",
        "JUDGED_LIMITS__events": "2",
        "JUDGED_SECOND": "second",
        "JUDGED_PART_SIZE": "5",
    }

    with judged_settings_env(env):
        judged = _Sample()

    assert (judged.name, judged.size, judged.limits) == ("lower", 0, {"events": 2})
    assert (judged.aliased, judged.part.size) == ("second", 5)


def test_an_option_given_to_one_construction_holds_in_the_block() -> None:
    with judged_settings_env({"OTHER_NAME": "other", "JUDGED_NAME": "judged"}):
        assert _Sample(_env_prefix="OTHER_").name == "other"  # pyright: ignore[reportCallIssue] - pydantic-settings takes the option at run time


def test_a_default_namespace_fallback_is_read_from_the_judged_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_DEFAULT_JUDGED_HOST", "from-process")

    with judged_settings_env({}):
        assert _Store().host == "unset"
    with judged_settings_env({"TAI_DEFAULT_JUDGED_HOST": "judged"}):
        assert _Store().host == "judged"


def test_nested_blocks_read_the_innermost_env() -> None:
    with judged_settings_env({"JUDGED_NAME": "outer"}):
        with judged_settings_env({"JUDGED_NAME": "inner"}):
            assert _Sample().name == "inner"
        assert _Sample().name == "outer"


def test_a_block_that_raises_leaves_settings_reading_the_process_env() -> None:
    with pytest.raises(RuntimeError, match="inside"), judged_settings_env({"JUDGED_NAME": "judged"}):
        raise RuntimeError("inside")

    assert _Sample().name == "from-process"


def test_a_thread_running_beside_the_block_reads_the_process_env() -> None:
    entered, read = threading.Event(), threading.Event()
    names: list[str] = []

    def beside() -> None:
        entered.wait(WAIT_TIMEOUT_S)
        names.append(_Sample().name)
        read.set()

    thread = threading.Thread(target=beside)
    thread.start()
    with judged_settings_env({"JUDGED_NAME": "judged"}):
        entered.set()
        assert read.wait(WAIT_TIMEOUT_S)
        assert _Sample().name == "judged"
    poll_until_blocking(lambda: not thread.is_alive())

    assert names == ["from-process"]


async def test_a_task_created_inside_the_block_reads_the_judged_env() -> None:
    async def read_name() -> str:
        return _Sample().name

    with judged_settings_env({"JUDGED_NAME": "judged"}):
        task = asyncio.create_task(read_name())

    assert await task == "judged"
    assert _Sample().name == "from-process"
