"""Values of every kind a checkpoint saver must store and read back unchanged, by name."""

from __future__ import annotations

import dataclasses
import enum
import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pydantic
from langchain_core.messages import AIMessage
from langgraph.types import Interrupt, Send


class Shade(enum.Enum):
    LIGHT = "light"
    DARK = "dark"


class Inner(pydantic.BaseModel):
    amount: Decimal
    at: datetime


class Outer(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(populate_by_name=True)

    count: int = pydantic.Field(alias="Count")
    inner: Inner


@dataclasses.dataclass
class Tally:
    total: int
    label: str = dataclasses.field(init=False, default="")


def _tally() -> Tally:
    tally = Tally(total=3)
    tally.label = "set after init"
    return tally


_TZ = timezone(timedelta(hours=2), "Plus Two")
_BERLIN = ZoneInfo("Europe/Berlin")

VALUES: dict[str, Any] = {
    "decimal": Decimal("1.50"),
    "timedelta": timedelta(seconds=90),
    "int_key_dict": {1: "a", 10: "b"},
    "tz_datetime": datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC),
    "date": date(2026, 1, 2),
    "time": time(3, 4, 5, 6),
    "uuid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
    "timezone": _TZ,
    "zoned_datetime": datetime(2026, 3, 1, 10, 0, tzinfo=_BERLIN),
    "zoned_datetime_fold": datetime(2026, 10, 25, 2, 30, tzinfo=_BERLIN, fold=1),
    "named_offset_datetime": datetime(2026, 1, 2, 3, 4, tzinfo=_TZ),
    "zoned_time": time(2, 30, tzinfo=_BERLIN, fold=1),
    "zoneinfo": _BERLIN,
    "pydantic_datetime": pydantic.TypeAdapter(datetime).validate_python("2026-03-01T10:00:00+02:00"),
    "pydantic_time": pydantic.TypeAdapter(time).validate_python("02:30:00-05:00"),
    "parsed_model": Inner.model_validate({"amount": "2.25", "at": "2026-01-01T00:00:00Z"}),
    "model": Outer(Count=5, inner=Inner(amount=Decimal("2.25"), at=datetime(2026, 1, 1, tzinfo=_BERLIN))),
    "enum": Shade.DARK,
    "tuple": (1, "a", (2, 3)),
    "set": {1, 2, 3},
    "frozenset": frozenset({"x", "y"}),
    "dataclass": _tally(),
    "nested_bytes": {"payload": b"\x00\x01binary", "buf": bytearray(b"\xff")},
    "message": AIMessage(content="hi", additional_kwargs={"amount": Decimal("3.75")}),
    "interrupt": Interrupt(value={"amount": Decimal("4.5")}, id="interrupt-1"),
    "send": Send("node_a", {"amount": Decimal("5.5")}),
}
