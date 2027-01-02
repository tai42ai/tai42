"""The scheduling protocol every scheduling backend implements: names and data.

A scheduling backend registers the marker tools (:data:`SCHEDULE_LIST_TOOL`,
:data:`SCHEDULE_DELETE_TOOL`) plus the backup restore's write
(:data:`SCHEDULE_IMPORT_TOOL`), and a ``schedule_task`` tool extension
(:data:`SCHEDULE_EXTENSION`) that branches a tool into ``<tool>_schedule_task``
(:data:`SCHEDULE_BRANCH_SUFFIX`). The create door dispatches that branch with the
schedule's name under :data:`SCHEDULE_NAME_KEY` and its typed cadence, dumped, under
:data:`SCHEDULE_CADENCE_KEY`.

A cadence is a :data:`ScheduleCadence`: an :class:`IntervalCadence` or a
:class:`CrontabCadence`, discriminated by ``kind``, validated by
:data:`SCHEDULE_CADENCE_ADAPTER`. The marker tools speak
:class:`ScheduleListRow` (list), :class:`ScheduleRecord` (import) and
:class:`ScheduleImportReport` (import); a schedule's read speaks
:class:`ScheduleDetail`. The models are data only; parsing friendly cadence specs is the
kit's.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, ClassVar, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel, PrincipalId
from tai42_contract.record_target import NON_TOOL_TARGET_NOUNS, refuse_another_targets_members
from tai42_contract.sessions.inputs import SessionInput
from tai42_contract.states import StateBinding, StateSubject
from tai42_contract.tools.retry import RetryLevel, ToolRetry

SCHEDULE_LIST_TOOL: Final = "backend_list_schedules"
SCHEDULE_GET_TOOL: Final = "backend_get_schedule"
SCHEDULE_DELETE_TOOL: Final = "backend_delete_schedule"
SCHEDULE_IMPORT_TOOL: Final = "backend_import_schedules"
#: The write of a recurring schedule whose target is a session or an agent: no tool, so no ``schedule_task`` branch.
SCHEDULE_INPUT_WRITE_TOOL: Final = "backend_write_input_schedule"
#: The share and unshare tools, the owner's two acts on a schedule's sharing.
SCHEDULE_SHARE_TOOL: Final = "backend_share_schedule"
SCHEDULE_UNSHARE_TOOL: Final = "backend_unshare_schedule"
#: The tools whose presence marks an installed scheduling backend.
SCHEDULE_MARKER_TOOLS: Final = (SCHEDULE_LIST_TOOL, SCHEDULE_DELETE_TOOL)
SCHEDULE_EXTENSION: Final = "schedule_task"
SCHEDULE_BRANCH_SUFFIX: Final = "_schedule_task"
#: The branch kwarg carrying the dumped :data:`ScheduleCadence`.
SCHEDULE_CADENCE_KEY: Final = "backend_schedule"
#: The branch kwarg carrying the schedule's name (its revocation handle).
SCHEDULE_NAME_KEY: Final = "backend_schedule_name"

#: A :class:`CrontabCadence`'s five fields, in the order a crontab expression lists them.
CRONTAB_FIELDS: Final = ("minute", "hour", "day_of_month", "month_of_year", "day_of_week")


class IntervalCadence(BaseModel):
    """Fire every ``every`` seconds; ``relative`` aligns the schedule to the interval's own clock."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["interval"] = "interval"
    every: float = Field(gt=0, allow_inf_nan=False, description="The interval in seconds.")
    relative: bool = False


class CrontabCadence(BaseModel):
    """Fire on a five-field crontab (minute, hour, day of month, month, day of week), its fields matched in UTC."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["crontab"] = "crontab"
    minute: str = "*"
    hour: str = "*"
    day_of_month: str = "*"
    month_of_year: str = "*"
    day_of_week: str = "*"

    @model_validator(mode="before")
    @classmethod
    def _expression(cls, data: Any) -> Any:
        """Split an ``expression``, the five fields in crontab order, into the fields.

        Applies only to a mapping carrying ``expression`` and none of the field keys; a mapping
        carrying both keeps ``expression`` as an unknown key, which the model refuses.
        """
        if not isinstance(data, dict):
            return data
        mapping = cast("dict[str, Any]", data)
        if "expression" not in mapping or any(field in mapping for field in CRONTAB_FIELDS):
            return mapping
        rest: dict[str, Any] = {key: value for key, value in mapping.items() if key != "expression"}
        expression: Any = mapping["expression"]
        if not isinstance(expression, str):
            raise ValueError("a crontab expression is a string")  # noqa: TRY004 - a before-hook: `expression` is no declared field, and pydantic reports a ValueError alone as a refusal
        parts = expression.split()
        if len(parts) != 5:
            raise ValueError(
                f"a crontab expression has 5 fields, got {len(parts)}; a pace in seconds is an interval cadence"
            )
        return {**rest, **dict(zip(CRONTAB_FIELDS, parts, strict=True))}

    @property
    def expression(self) -> str:
        """The five-field crontab expression; validating ``{"expression": ...}`` with it gives this cadence back."""
        return " ".join(getattr(self, field) for field in CRONTAB_FIELDS)


ScheduleCadence = Annotated[IntervalCadence | CrontabCadence, Field(discriminator="kind")]
#: Validates a dumped :data:`ScheduleCadence` (a ``kind``-tagged mapping or its JSON) into its model.
SCHEDULE_CADENCE_ADAPTER: Final[TypeAdapter[IntervalCadence | CrontabCadence]] = TypeAdapter(ScheduleCadence)


#: The schedule's owned kind: a team thing.
SCHEDULE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="schedules", feature="schedules", noun=KindNoun(one="schedule", many="schedules")
)


class ScheduleOwnership(BaseModel):
    """The ownership fields a schedule's store holds beside its definition.

    The record's ``runs_as`` key and its fingerprint ride its job kwargs, where its fire reads
    them; :class:`OwnedSchedule` is the two together.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: PrincipalId
    visibility: Literal["private", "shared"]
    enabled: bool
    shared_with: Annotated[list[PrincipalId], Field(min_length=1)] | Literal["*"] | None
    transferred_by: PrincipalId | None = None
    transferred_at: datetime | None = None


class OwnedSchedule(OwnedRecord):
    """A schedule as the one ownership check reads it: its ownership fields and its ``runs_as`` pair."""

    model_config = ConfigDict(extra="forbid")

    ownership_kind: ClassVar[OwnedKind] = SCHEDULE_KIND

    def stored_ownership(self) -> ScheduleOwnership:
        """The fields of this record its store holds: all but the ``runs_as`` pair."""
        return ScheduleOwnership.model_validate(self.model_dump(exclude={"runs_as", "runs_as_fingerprint"}))


class ScheduleRecord(BaseModel):
    """One exported or imported schedule: the durable definition and its ownership, never runtime state."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    target_kind: ConversationTargetKind
    target_name: str = Field(min_length=1, description="The tool, session or agent template the schedule fires.")
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(
        default_factory=dict,
        description="The tool arguments plus the reserved door stamps the fire needs.",
    )
    cadence: ScheduleCadence
    paused: bool
    ownership: ScheduleOwnership


class ScheduleRowError(BaseModel):
    """A backend's last scheduling failure for a schedule, when the backend records one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message: str
    at_iso: str | None = None


def posix_to_utc_iso(ts: float) -> str:
    """The UTC ISO-8601 form of the POSIX timestamp ``ts``."""
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


class ScheduleListRow(BaseModel):
    """One row of the schedule listing: no arguments, no kwargs.

    ``paused`` is the owner's pause; ``enabled``, ``owner``, ``visibility``, ``shared_with``,
    ``runs_as``, ``runs_as_fingerprint``, ``transferred_by`` and ``transferred_at`` are the
    schedule's ownership fields; the ``runs_as`` pair is absent on a schedule that runs as no key.
    ``next_run_at_ts`` is the next run's POSIX timestamp, ``None`` when the schedule has no next
    run (``0.0`` is a timestamp like any other). ``next_run_at_iso`` is derived from it, the UTC
    ISO-8601 form or ``None``: a row is built without it, and a given value that disagrees with
    the timestamp is refused.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    target_kind: ConversationTargetKind
    target_name: str
    cadence: ScheduleCadence
    paused: bool
    enabled: bool
    owner: PrincipalId
    visibility: Literal["private", "shared"]
    shared_with: list[PrincipalId] | Literal["*"] | None
    runs_as: str | None = None
    runs_as_fingerprint: str | None = None
    transferred_by: PrincipalId | None = None
    transferred_at: datetime | None = None
    next_run_at_ts: float | None = None
    next_run_at_iso: str | None = None
    error: ScheduleRowError | None = None

    @model_validator(mode="after")
    def _next_run_at_iso(self) -> ScheduleListRow:
        ts = self.next_run_at_ts
        derived = None if ts is None else posix_to_utc_iso(ts)
        if "next_run_at_iso" in self.model_fields_set and self.next_run_at_iso != derived:
            raise ValueError(
                f"next_run_at_iso {self.next_run_at_iso!r} disagrees with next_run_at_ts {ts!r} (derived {derived!r})"
            )
        self.next_run_at_iso = derived
        return self


class ScheduleDetail(ScheduleListRow):
    """One schedule as its read replies it: the listing row plus the arguments it fires with.

    ``args`` and ``kwargs`` are the fired tool's arguments plus the reserved door stamps the
    fire needs, as in :class:`ScheduleRecord`.
    """

    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)


ScheduleImportMode = Literal["skip", "overwrite"]


class ScheduleImportError(BaseModel):
    """One import row the backend refused, at its ``index`` in the rows it was handed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int
    name: str | None
    error: str


class ScheduleImportReport(BaseModel):
    """What a schedule import did: counts per outcome, the rows left as stored, and the refused rows.

    ``skipped_existing`` holds the ``index`` (in the rows the backend was handed) of each row whose
    name was already stored and was left untouched; a row neither in it nor in ``errors`` was written.
    """

    model_config = ConfigDict(extra="forbid")

    created: int
    updated: int
    skipped: int
    skipped_existing: list[int]
    errors: list[ScheduleImportError]


class ScheduleCreate(ParkableDoorMixin):
    """Create a schedule that fires its target on ``cadence``, or once now when no cadence is given.

    ``target_kind`` and ``target_name`` name what each fire reaches: a ``tool`` gets a run, a
    ``session`` (by its id) or an ``agent`` (by its template's name) gets an input.

    A ``tool`` target takes ``tool_kwargs``, the arguments each fire passes to the tool, the tool's
    alone and forwarded untouched — a tool whose OWN argument is named ``subject`` carries it here like
    any argument — ``retry``, the choice each fire's call is made at, and the four
    :class:`ParkableDoorMixin` jqs (``start_expr`` builds the fired tool's kwargs; ``cancel_expr`` /
    ``resume_expr`` act on the run's parked interactions; ``extras_expr`` builds the started run's
    extras), each evaluated over the fired tool's arguments with the run's parked interactions bound as
    ``$parked``. A ``session`` or ``agent`` target takes ``input``, the input each fire delivers,
    required, and ``start_expr`` alone.

    ``subject`` is the OPTIONAL top-level door field naming the ``schedule``-door state context each
    fire re-establishes: the create door stamps it onto the job, and the fire keys its state writes and
    parks on it (it never reaches the base tool). ``state_binding`` is the OPTIONAL door-layer binding
    the fire applies around the started tool alone (never the base tool's). ``schedule_name`` names a
    recurring schedule; without it the door derives one from the target, its arguments or input, the
    subject, the binding, the expressions and the cadence.
    """

    model_config = ConfigDict(extra="forbid")

    target_kind: ConversationTargetKind
    target_name: str = Field(min_length=1, description="The base tool, the session's id or the agent template's name.")
    tool_kwargs: dict[str, Any] = Field(default_factory=dict)
    input: SessionInput | None = Field(default=None, description="The input each fire delivers to a session or agent.")
    retry: ToolRetry = RetryLevel.NEVER_REACHED
    cadence: ScheduleCadence | None = Field(default=None, description="The cadence; none fires the target once now.")
    schedule_name: str | None = Field(default=None, min_length=1)
    runs_as: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The api key every fire of a recurring schedule runs as: required with access control on, "
            "refused with it off, where the schedule runs as the deployment. A run-once schedule carries "
            "none and runs as its caller."
        ),
    )
    subject: StateSubject | None = None
    state_binding: StateBinding | None = None

    @model_validator(mode="after")
    def _door_rules(self) -> ScheduleCreate:
        if self.schedule_name is not None and self.cadence is None:
            raise ValueError("schedule_name needs a cadence; a run-once schedule has no name")
        if self.runs_as is not None and self.cadence is None:
            raise ValueError("runs_as needs a cadence; a run-once schedule runs as its caller")
        record = "schedule" if self.schedule_name is None else f"schedule {self.schedule_name}"
        if self.target_kind == "tool" and self.target_name.endswith(SCHEDULE_BRANCH_SUFFIX):
            raise ValueError("target_name names a schedule vehicle; pass the base tool and a cadence")
        refuse_another_targets_members(
            record,
            self,
            self.target_kind,
            shaped="run",
            retry=self.retry,
            tool_kwargs=self.tool_kwargs,
            session_input=self.input,
        )
        if self.target_kind != "tool" and self.input is None:
            raise ValueError(f"{record} targets {NON_TOOL_TARGET_NOUNS[self.target_kind]}; it needs an input")
        return self
