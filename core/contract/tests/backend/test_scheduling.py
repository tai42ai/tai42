"""The scheduling protocol's models: cadences, the record, the list row, the import report, the create body."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.backend import (
    SCHEDULE_BRANCH_SUFFIX,
    SCHEDULE_CADENCE_ADAPTER,
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleCreate,
    ScheduleImportReport,
    ScheduleListRow,
    ScheduleOwnership,
    ScheduleRecord,
)
from tai42_contract.schema_export import build_document_schemas


def test_both_cadences_parse_through_the_discriminator() -> None:
    interval = SCHEDULE_CADENCE_ADAPTER.validate_python({"kind": "interval", "every": 30})
    crontab = SCHEDULE_CADENCE_ADAPTER.validate_python({"kind": "crontab", "minute": "0", "hour": "9"})
    assert isinstance(interval, IntervalCadence)
    assert interval == IntervalCadence(every=30.0)
    assert interval.relative is False
    assert isinstance(crontab, CrontabCadence)
    assert crontab == CrontabCadence(minute="0", hour="9")
    assert crontab.day_of_week == "*"


def test_the_adapter_reads_a_cadence_from_its_json() -> None:
    cadence = SCHEDULE_CADENCE_ADAPTER.validate_json('{"kind": "crontab", "expression": "0 9 * * 1"}')
    assert cadence == CrontabCadence(minute="0", hour="9", day_of_week="1")


def test_the_discriminator_refuses_an_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        SCHEDULE_CADENCE_ADAPTER.validate_python({"kind": "solar", "every": 1})


def test_a_redbeat_tagged_definition_is_not_a_cadence() -> None:
    with pytest.raises(ValidationError):
        SCHEDULE_CADENCE_ADAPTER.validate_python({"__type__": "interval", "every": 30, "relative": False})


@pytest.mark.parametrize("every", [0, -1, -0.5])
def test_an_interval_must_be_positive(every: float) -> None:
    with pytest.raises(ValidationError):
        IntervalCadence(every=every)


def test_an_interval_must_be_finite() -> None:
    with pytest.raises(ValidationError):
        IntervalCadence(every=float("inf"))
    with pytest.raises(ValidationError):
        SCHEDULE_CADENCE_ADAPTER.validate_json('{"kind": "interval", "every": 1e400}')


def test_a_five_field_expression_maps_in_order() -> None:
    cadence = CrontabCadence.model_validate({"expression": "*/5 1 2 3 4"})
    assert cadence.model_dump() == {
        "kind": "crontab",
        "minute": "*/5",
        "hour": "1",
        "day_of_month": "2",
        "month_of_year": "3",
        "day_of_week": "4",
    }


def test_a_six_field_expression_drops_the_leading_seconds() -> None:
    cadence = SCHEDULE_CADENCE_ADAPTER.validate_python({"kind": "crontab", "expression": "30 0 9 * * 1"})
    assert cadence == CrontabCadence(minute="0", hour="9", day_of_week="1")


@pytest.mark.parametrize(("expression", "count"), [("* * * *", 4), ("* * * * * * *", 7)])
def test_an_expression_of_another_length_is_refused(expression: str, count: int) -> None:
    with pytest.raises(ValidationError, match=rf"a crontab expression has 5 fields \(6 with seconds\); got {count}"):
        CrontabCadence.model_validate({"expression": expression})


def test_an_expression_beside_a_field_is_refused() -> None:
    with pytest.raises(ValidationError):
        CrontabCadence.model_validate({"expression": "* * * * *", "minute": "0"})


@pytest.mark.parametrize(
    "cadence",
    [
        CrontabCadence(),
        CrontabCadence(minute="0", hour="9"),
        CrontabCadence(minute="*/5", hour="1-3", day_of_month="2,4", month_of_year="3", day_of_week="mon"),
    ],
)
def test_the_expression_validates_back_to_its_cadence(cadence: CrontabCadence) -> None:
    assert CrontabCadence.model_validate({"expression": cadence.expression}) == cadence


def test_the_expression_lists_the_five_fields_in_order() -> None:
    cadence = CrontabCadence(minute="*/5", hour="1", day_of_month="2", month_of_year="3", day_of_week="4")
    assert cadence.expression == "*/5 1 2 3 4"
    assert CrontabCadence().expression == "* * * * *"


def test_a_crontab_dumps_its_fields_only() -> None:
    dumped = CrontabCadence.model_validate({"expression": "0 9 * * *"}).model_dump(mode="json")
    assert "expression" not in dumped


_OWNERSHIP: dict[str, Any] = {"owner": "alice", "visibility": "private", "enabled": True, "shared_with": None}


def _record(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "nightly",
        "target_kind": "tool",
        "target_name": "echo",
        "args": [],
        "kwargs": {"text": "hi"},
        "cadence": {"kind": "interval", "every": 60},
        "paused": False,
        "ownership": _OWNERSHIP,
        **overrides,
    }


def test_a_record_without_its_ownership_is_refused() -> None:
    row = _record()
    del row["ownership"]
    with pytest.raises(ValidationError):
        ScheduleRecord.model_validate(row)


def test_an_owned_schedule_stores_its_ownership_without_the_key_pair() -> None:
    record = OwnedSchedule(**_OWNERSHIP, runs_as="k1", runs_as_fingerprint="fp-1")
    assert record.stored_ownership() == ScheduleOwnership(**_OWNERSHIP)


def test_a_record_round_trips() -> None:
    record = ScheduleRecord.model_validate(_record())
    assert ScheduleRecord.model_validate(record.model_dump(mode="json")) == record


def test_a_record_refuses_an_unknown_key() -> None:
    with pytest.raises(ValidationError):
        ScheduleRecord.model_validate(_record(schedule={"__type__": "interval", "every": 60}))


@pytest.mark.parametrize("member", ["target_kind", "target_name"])
def test_a_record_without_its_target_is_refused(member: str) -> None:
    row = _record()
    del row[member]
    with pytest.raises(ValidationError):
        ScheduleRecord.model_validate(row)


def test_a_record_carries_its_pause_and_refuses_none() -> None:
    assert ScheduleRecord.model_validate(_record(paused=True)).paused is True
    row = _record()
    del row["paused"]
    with pytest.raises(ValidationError):
        ScheduleRecord.model_validate(row)


def test_a_list_row_carries_no_kwargs() -> None:
    row = {
        "name": "n",
        "target_kind": "tool",
        "target_name": "echo",
        "cadence": {"kind": "interval", "every": 5},
        "paused": False,
        "enabled": True,
        "owner": "alice",
        "visibility": "private",
        "shared_with": None,
    }
    assert ScheduleListRow.model_validate(row).error is None
    with pytest.raises(ValidationError):
        ScheduleListRow.model_validate({**row, "kwargs": {}})
    with_error = ScheduleListRow.model_validate({**row, "error": {"message": "lost", "at_iso": "2026-01-01T00:00:00"}})
    assert with_error.error is not None
    assert with_error.error.message == "lost"


_ROW: dict[str, Any] = {
    "name": "n",
    "target_kind": "tool",
    "target_name": "echo",
    "cadence": {"kind": "interval", "every": 5},
    "paused": False,
    "enabled": True,
    "owner": "alice",
    "visibility": "private",
    "shared_with": None,
}


def test_a_list_row_without_a_next_run_has_no_iso() -> None:
    row = ScheduleListRow.model_validate(_ROW)
    assert row.next_run_at_ts is None
    assert row.next_run_at_iso is None


@pytest.mark.parametrize(
    ("ts", "iso"),
    [(0.0, "1970-01-01T00:00:00+00:00"), (1767225600.5, "2026-01-01T00:00:00.500000+00:00")],
)
def test_a_list_row_derives_the_iso_from_the_timestamp(ts: float, iso: str) -> None:
    assert ScheduleListRow.model_validate({**_ROW, "next_run_at_ts": ts}).next_run_at_iso == iso


def test_a_list_row_accepts_the_iso_it_derives() -> None:
    row = ScheduleListRow.model_validate({**_ROW, "next_run_at_ts": 0.0})
    assert ScheduleListRow.model_validate(row.model_dump(mode="json")) == row


@pytest.mark.parametrize(
    "fields",
    [
        {"next_run_at_ts": 0.0, "next_run_at_iso": "2026-01-01T00:00:00+00:00"},
        {"next_run_at_ts": 0.0, "next_run_at_iso": None},
        {"next_run_at_iso": "1970-01-01T00:00:00+00:00"},
    ],
)
def test_a_list_row_refuses_an_iso_that_disagrees_with_the_timestamp(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="disagrees with next_run_at_ts"):
        ScheduleListRow.model_validate({**_ROW, **fields})


def test_an_import_report_refuses_an_unknown_key() -> None:
    report: dict[str, Any] = {"created": 1, "updated": 0, "skipped": 0, "skipped_existing": [0, 3], "errors": []}
    assert ScheduleImportReport.model_validate(report).skipped_existing == [0, 3]
    with pytest.raises(ValidationError):
        ScheduleImportReport.model_validate({**report, "extra": 1})
    with pytest.raises(ValidationError):
        ScheduleImportReport.model_validate({key: value for key, value in report.items() if key != "skipped"})


def test_create_accepts_a_base_tool_and_a_cadence() -> None:
    body = ScheduleCreate.model_validate(
        {
            "target_kind": "tool",
            "target_name": "echo",
            "cadence": {"kind": "crontab", "minute": "0"},
            "schedule_name": "daily",
        }
    )
    assert body.cadence == CrontabCadence(minute="0")
    assert ScheduleCreate.model_validate({"target_kind": "tool", "target_name": "echo"}).cadence is None


def test_create_refuses_a_name_without_a_cadence() -> None:
    with pytest.raises(ValidationError, match="schedule_name needs a cadence; a run-once schedule has no name"):
        ScheduleCreate.model_validate({"target_kind": "tool", "target_name": "echo", "schedule_name": "daily"})


def test_create_refuses_runs_as_without_a_cadence() -> None:
    with pytest.raises(ValidationError, match="runs_as needs a cadence; a run-once schedule runs as its caller"):
        ScheduleCreate.model_validate({"target_kind": "tool", "target_name": "echo", "runs_as": "k-fire"})


def test_create_refuses_a_vehicle_tool_target() -> None:
    with pytest.raises(ValidationError, match="target_name names a schedule vehicle; pass the base tool and a cadence"):
        ScheduleCreate.model_validate(
            {
                "target_kind": "tool",
                "target_name": f"echo{SCHEDULE_BRANCH_SUFFIX}",
                "cadence": {"kind": "interval", "every": 5},
            }
        )


def test_create_refuses_schedule_kwargs() -> None:
    with pytest.raises(ValidationError):
        ScheduleCreate.model_validate(
            {"target_kind": "tool", "target_name": "echo", "schedule_kwargs": {"cron": "* * * * *"}}
        )


def _cadence_schema(document: dict[str, Any]) -> dict[str, Any]:
    cadence = document["properties"]["cadence"]
    for option in cadence.get("anyOf", [cadence]):
        if "oneOf" in option:
            return option
    raise AssertionError(f"no oneOf on cadence: {cadence}")


@pytest.mark.parametrize("name", ["ScheduleCreate", "ScheduleListRow", "ScheduleRecord"])
def test_the_served_documents_discriminate_the_cadence_on_kind(name: str) -> None:
    document = build_document_schemas()["documents"][name]
    cadence = _cadence_schema(document)
    assert cadence["discriminator"]["propertyName"] == "kind"
    assert set(cadence["discriminator"]["mapping"]) == {"interval", "crontab"}


_INPUT: dict[str, Any] = {"text": "the daily digest", "attachments": ["m-1"]}


@pytest.mark.parametrize("kind", ["session", "agent"])
def test_create_names_a_session_or_agent_target_with_its_input(kind: str) -> None:
    body = ScheduleCreate.model_validate(
        {
            "target_kind": kind,
            "target_name": "s-1",
            "input": _INPUT,
            "start_expr": {"content": ".text"},
            "cadence": {"kind": "interval", "every": 60},
            "schedule_name": "daily",
        }
    )
    assert (body.target_kind, body.target_name) == (kind, "s-1")
    assert body.input is not None
    assert body.input.text == "the daily digest"
    assert ScheduleCreate.model_validate(body.model_dump(mode="json")) == body


@pytest.mark.parametrize("kind", ["tool", "session", "agent"])
def test_a_record_and_a_list_row_read_back_on_each_target_kind(kind: str) -> None:
    record = ScheduleRecord.model_validate(_record(target_kind=kind, target_name="t-1"))
    assert (record.target_kind, record.target_name) == (kind, "t-1")
    assert ScheduleRecord.model_validate(record.model_dump(mode="json")) == record
    row = ScheduleListRow.model_validate({**_ROW, "target_kind": kind, "target_name": "t-1"})
    assert (row.target_kind, row.target_name) == (kind, "t-1")


@pytest.mark.parametrize("kind", ["session", "agent"])
def test_create_refuses_a_session_or_agent_target_without_an_input(kind: str) -> None:
    noun = {"session": "a session", "agent": "an agent"}[kind]
    with pytest.raises(ValidationError, match=f"schedule daily targets {noun}; it needs an input"):
        ScheduleCreate.model_validate(
            {
                "target_kind": kind,
                "target_name": "s-1",
                "cadence": {"kind": "interval", "every": 60},
                "schedule_name": "daily",
            }
        )


@pytest.mark.parametrize(
    ("members", "named"),
    [
        ({"cancel_expr": {"content": "null"}}, "cancel_expr"),
        ({"resume_expr": {"content": "null"}}, "resume_expr"),
        ({"extras_expr": {"content": "{}"}}, "extras_expr"),
        ({"tool_kwargs": {"text": "hi"}}, "tool_kwargs"),
        ({"cancel_expr": {"content": "null"}, "tool_kwargs": {"text": "hi"}}, "cancel_expr and tool_kwargs"),
    ],
)
@pytest.mark.parametrize("kind", ["session", "agent"])
def test_create_refuses_a_tool_targets_member_on_a_session_or_agent(
    kind: str, members: dict[str, Any], named: str
) -> None:
    noun = {"session": "a session", "agent": "an agent"}[kind]
    with pytest.raises(
        ValidationError, match=f"schedule daily targets {noun}; {named} can only shape a tool target's run"
    ):
        ScheduleCreate.model_validate(
            {
                "target_kind": kind,
                "target_name": "s-1",
                "input": _INPUT,
                "cadence": {"kind": "interval", "every": 60},
                "schedule_name": "daily",
                **members,
            }
        )


def test_create_refuses_an_input_on_a_tool_target() -> None:
    with pytest.raises(ValidationError, match="schedule daily targets a tool; input can only be a session's"):
        ScheduleCreate.model_validate(
            {
                "target_kind": "tool",
                "target_name": "echo",
                "input": _INPUT,
                "cadence": {"kind": "interval", "every": 60},
                "schedule_name": "daily",
            }
        )


def test_a_run_once_refusal_names_no_schedule() -> None:
    with pytest.raises(ValidationError, match="schedule targets a session; it needs an input"):
        ScheduleCreate.model_validate({"target_kind": "session", "target_name": "s-1"})


def test_a_vehicle_name_is_a_tool_targets_rule_alone() -> None:
    body = ScheduleCreate.model_validate(
        {"target_kind": "session", "target_name": f"s-1{SCHEDULE_BRANCH_SUFFIX}", "input": _INPUT}
    )
    assert body.target_name == f"s-1{SCHEDULE_BRANCH_SUFFIX}"


@pytest.mark.parametrize("model", [ScheduleCreate, ScheduleRecord, ScheduleListRow])
def test_the_target_takes_the_place_of_the_tool(model: type[Any]) -> None:
    fields = set(model.model_fields)
    assert {"target_kind", "target_name"} <= fields
    assert not fields & {"tool", "tool_name"}
