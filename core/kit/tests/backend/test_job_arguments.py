"""The JSON data a queued job carries its tool arguments in, and the arguments it refuses."""

from __future__ import annotations

import dataclasses
import enum
import json
import math
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, Field, SecretBytes, SecretStr
from tai42_contract.secrets import SecretValue

from tai42_kit.backend.job_arguments import JobArgumentError, job_arguments


class Level(enum.Enum):
    LOW = "low"


@dataclasses.dataclass
class Window:
    start: datetime
    size: int


class Item(BaseModel):
    label: str
    count: int = Field(default=1, alias="item-count")


class Holder(BaseModel):
    keep: int
    hidden: int = Field(default=0, exclude=True)


class Credentials(BaseModel):
    user: str
    token: SecretStr


def test_faithful_values_travel_as_their_json_data() -> None:
    when = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    args, kwargs = job_arguments(
        (Level.LOW, Decimal("1.10")),
        {
            "item": Item.model_validate({"label": "a", "item-count": 3}),
            "window": Window(start=when, size=2),
            "items": [Item(label="b")],
            "by_key": {1: when},
            "pair": (1, "x"),
            "plain": {"n": None, "flag": True},
        },
    )

    assert args == ["low", "1.10"]
    assert kwargs == {
        "item": {"label": "a", "item-count": 3},
        "window": {"start": "2030-01-02T03:04:05Z", "size": 2},
        "items": [{"label": "b", "item-count": 1}],
        "by_key": {"1": "2030-01-02T03:04:05Z"},
        "pair": [1, "x"],
        "plain": {"n": None, "flag": True},
    }
    json.dumps([args, kwargs])


@pytest.mark.parametrize(
    ("value", "where"),
    [
        (SecretStr("hunter2"), "'value'"),
        (SecretBytes(b"hunter2"), "'value'"),
        (Credentials(user="alice", token=SecretStr("hunter2")), "'value'"),
        (Holder(keep=1, hidden=5), "'value'"),
        ([Holder(keep=1, hidden=5)], "'value[0]'"),
        ({"inner": SecretStr("hunter2")}, "\"value['inner']\""),
        (bytearray(b"raw"), "'value'"),
    ],
)
def test_a_value_its_json_form_does_not_give_back_is_refused(value: Any, where: str) -> None:
    with pytest.raises(JobArgumentError, match=f"{re.escape(where)} cannot travel as JSON data"):
        job_arguments((), {"value": value})


def test_the_refusal_never_carries_the_secret() -> None:
    with pytest.raises(JobArgumentError) as refused:
        job_arguments((), {"token": SecretStr("hunter2")})

    assert "hunter2" not in str(refused.value)


class Reading(BaseModel):
    level: float


@pytest.mark.parametrize(
    ("value", "where"),
    [
        (math.nan, "'value'"),
        (math.inf, "'value'"),
        (-math.inf, "'value'"),
        ({"inner": [1.5, math.inf]}, "\"value['inner'][1]\""),
        (Reading(level=-math.inf), "\"value['level']\""),
    ],
)
def test_a_value_whose_json_data_holds_a_non_finite_number_is_refused(value: Any, where: str) -> None:
    with pytest.raises(JobArgumentError, match=f"{re.escape(where)} has no JSON number"):
        job_arguments((), {"value": value})


@pytest.mark.parametrize(
    ("value", "where"),
    [
        ({"a": {(1, 2): "x"}}, "\"value['a'] key (1, 2)\""),
        ({"k": {("a",): 1}}, "\"value['k'] key ('a',)\""),
    ],
)
def test_a_container_key_its_json_string_does_not_give_back_is_refused(value: Any, where: str) -> None:
    with pytest.raises(JobArgumentError, match=f"{re.escape(where)} cannot travel as JSON data"):
        job_arguments((), {"value": value})


@pytest.mark.parametrize("value", [SecretValue(3), b"\xff", {frozenset({1}): "x"}])
def test_a_value_with_no_json_form_is_refused_naming_its_argument(value: Any) -> None:
    with pytest.raises(JobArgumentError, match="'args\\[0\\]' has no JSON form"):
        job_arguments((value,), {})
