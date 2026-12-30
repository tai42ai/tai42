"""The restore of a hook or a schedule at a session or an agent: its target and stored input checked as the create does.

A target the create refuses is a per-record rejection; a stored input's media are claimed for the record, settled once
it is written and dropped where it is not; a record written over a stored one releases the media that one held its
stored input no longer names.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import ScheduleRecord
from tai42_contract.sessions import AgentTemplateOwnership
from tai42_kit.utils.schedule_subject import SCHEDULE_INPUT_ARG, in_platform_schedule_write

from tai42_skeleton.backup import schedule_input_restore, schedules_section, webhooks_section
from tai42_skeleton.backup.registry import BackupRegistry, import_mode
from tai42_skeleton.interactions.media_claims import media_refusal
from tai42_skeleton.interactions.record_media_claims import RecordClaims
from tai42_skeleton.operations import record_target
from tai42_skeleton.sessions import template_reach

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.schedule_store import FakeScheduleStore

_OWNERSHIP = {"owner": "alice", "visibility": "private", "enabled": True, "shared_with": None}


@pytest.fixture
def media(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Every target the owner's to fire at; each claim, drop, settle and release recorded, ``lost`` ones refused.

    A media of ``standing`` is one its record's earlier written definition claimed: the write's claim makes none.
    """
    state = SimpleNamespace(
        checked=[], claimed=[], dropped=[], settled=[], marked=[], kept=[], released=[], lost=set(), standing=set()
    )

    async def checked(target_kind: str, target_name: str, *, owner: str) -> str:
        state.checked.append((target_kind, target_name, owner))
        return "scripted"

    async def claimed(kind: str, record_id: str, media_ids: list[str], *, principal: str) -> RecordClaims:
        for media_id in media_ids:
            if media_id in state.lost:
                raise media_refusal(media_id)
        state.claimed.append((kind, record_id, list(media_ids)))
        made = tuple(media_id for media_id in media_ids if media_id not in state.standing)
        return RecordClaims(made=made, settles=tuple(media_ids))

    async def dropped(kind: str, record_id: str, claims: RecordClaims) -> None:
        state.dropped.append((kind, record_id, list(claims.made)))

    async def settled(kind: str, record_id: str, claims: RecordClaims) -> None:
        state.settled.append((kind, record_id, list(claims.settles)))

    async def marked(media_id: str, *, kind: str, record_id: str) -> None:
        state.marked.append((kind, record_id, media_id))

    async def kept(media_id: str) -> None:
        state.kept.append(media_id)

    async def released(media_id: str, *, kind: str, record_id: str) -> None:
        state.released.append((kind, record_id, media_id))

    async def images_checked(session_kind: str, media_ids: list[str]) -> None:
        return None

    for module in (record_target, schedule_input_restore):
        monkeypatch.setattr(module, "checked_record_target", checked)
    monkeypatch.setattr(record_target, "refuse_unread_attachments", images_checked)
    monkeypatch.setattr(record_target, "claim_record_media", claimed)
    monkeypatch.setattr(record_target, "drop_record_claims", dropped)
    for module in (record_target, schedule_input_restore):
        monkeypatch.setattr(module, "settle_record_claims", settled)
    monkeypatch.setattr(record_target, "let_go_owned_media", marked)
    monkeypatch.setattr(record_target, "keep_named_media", kept)
    monkeypatch.setattr(record_target, "release_owned_media", released)
    return state


# -- hooks ----------------------------------------------------------------------------------------


def _hook(name: str, target_kind: str = "agent", target_name: str = "helper", **fields: Any) -> dict[str, Any]:
    return {
        "name": name,
        "topic": "t",
        "owner": "alice",
        "target_kind": target_kind,
        "target_name": target_name,
        "runs_as": None,
        "runs_as_fingerprint": None,
        **fields,
    }


def _hooks(*hooks: dict[str, Any]) -> dict[str, Any]:
    return {"hooks": list(hooks), "trigger_links": [], "topic_verifiers": {}, "tombstones": []}


async def test_a_restored_hook_at_a_session_not_its_owner_s_is_refused_and_the_rest_restored(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def bob_s(session_id: str) -> object:
        return SimpleNamespace(owner="bob", kind="scripted")

    monkeypatch.setattr("tai42_skeleton.operations.conversations.target_reference.read_record", bob_s)
    report = await webhooks_section._import_webhooks(
        _hooks(_hook("foreign", "session", "s-9", input={"text": "hi"}), _hook("sound", "tool", "notify"))
    )

    assert report.errors == ["hook 'foreign': session s-9 is not yours"]
    assert (report.skipped, report.created) == (1, 1)
    assert set(await store.manager.list_hooks()) == {"sound"}


async def test_a_restored_hook_claims_its_stored_input_s_media_and_settles_them(store, media: SimpleNamespace) -> None:
    report = await webhooks_section._import_webhooks(
        _hooks(_hook("beacon", input={"text": "hi", "attachments": ["m1"]}))
    )

    assert (report.errors, report.created) == ([], 1)
    assert media.checked == [("agent", "helper", "alice")]
    assert media.claimed == media.settled == [("hook", "beacon", ["m1"])]
    assert media.dropped == []


async def test_a_restored_hook_whose_media_is_gone_is_refused_and_the_rest_restored(
    store, media: SimpleNamespace
) -> None:
    media.lost.add("m-gone")
    report = await webhooks_section._import_webhooks(
        _hooks(_hook("beacon", input={"text": "hi", "attachments": ["m-gone"]}), _hook("sound", "tool", "notify"))
    )

    assert report.errors == ["hook 'beacon': media m-gone is unknown, expired or not yours"]
    assert set(await store.manager.list_hooks()) == {"sound"}


@pytest.mark.usefixtures("process_app_bound")
async def test_a_hook_restore_refused_after_the_claim_drops_the_claims_it_made(store, media: SimpleNamespace) -> None:
    report = await webhooks_section._import_webhooks(
        _hooks(_hook("beacon", input={"text": "hi", "attachments": ["m1"]}, start_expr={"content": ".foo |"}))
    )

    assert len(report.errors) == 1
    assert "start_expr is refused" in report.errors[0]
    assert media.claimed == media.dropped == [("hook", "beacon", ["m1"])]
    assert media.settled == []
    assert await store.manager.list_hooks() == {}


async def test_a_hook_restored_over_a_stored_one_releases_what_that_one_held(store, media: SimpleNamespace) -> None:
    await webhooks_section._import_webhooks(_hooks(_hook("beacon", input={"text": "hi", "attachments": ["m-old"]})))
    with import_mode("overwrite"):
        report = await webhooks_section._import_webhooks(
            _hooks(_hook("beacon", input={"text": "hi", "attachments": ["m-new"]}))
        )

    assert (report.errors, report.updated) == ([], 1)
    assert media.released == [("hook", "beacon", "m-old")]


# -- schedules ------------------------------------------------------------------------------------


class _ScheduleBackend:
    """The backend's import: each imported row answered as ``outcome`` says."""

    def __init__(self) -> None:
        self.forwarded: list[list[Any]] = []
        self.outcome: dict[int, str] = {}
        self.failure: Exception | None = None

    async def run_tool(self, key: str, arguments: dict[str, Any]) -> Any:
        assert in_platform_schedule_write()
        rows = arguments["schedules"]
        self.forwarded.append(rows)
        if self.failure is not None:
            raise self.failure
        errors = [
            {"index": index, "name": rows[index]["name"], "error": "refused"}
            for index, outcome in self.outcome.items()
            if outcome == "error"
        ]
        existing = [index for index, outcome in self.outcome.items() if outcome == "existing"]
        return {
            "created": len(rows) - len(errors) - len(existing),
            "updated": 0,
            "skipped": len(errors),
            "skipped_existing": existing,
            "errors": errors,
        }


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch, schedule_store: FakeScheduleStore) -> _ScheduleBackend:
    tool = _ScheduleBackend()
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tool))
    return tool


def _schedule(name: str, target_kind: str = "agent", target_name: str = "helper", **kwargs: Any) -> dict[str, Any]:
    return {
        "name": name,
        "target_kind": target_kind,
        "target_name": target_name,
        "args": [],
        "kwargs": kwargs,
        "cadence": {"kind": "interval", "every": 60.0, "relative": False},
        "paused": False,
        "ownership": _OWNERSHIP,
    }


def _held(*media_ids: str) -> dict[str, Any]:
    return {SCHEDULE_INPUT_ARG: {"text": "digest", "attachments": list(media_ids)}}


async def test_a_restored_schedule_at_a_session_not_its_owner_s_is_refused_and_not_forwarded(
    backend: _ScheduleBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def bob_s(session_id: str) -> object:
        return SimpleNamespace(owner="bob", kind="scripted")

    monkeypatch.setattr("tai42_skeleton.operations.conversations.target_reference.read_record", bob_s)
    foreign, sound = _schedule("foreign", "session", "s-9", **_held()), _schedule("sound", "tool", "notify")

    report = await schedules_section._import_schedules([foreign, sound])

    assert backend.forwarded == [[sound]]
    assert report.errors == ["schedule 'foreign' (row 0): session s-9 is not yours"]


async def test_a_restored_schedule_whose_media_is_gone_is_refused_and_not_forwarded(
    backend: _ScheduleBackend, media: SimpleNamespace
) -> None:
    media.lost.add("m-gone")

    report = await schedules_section._import_schedules([_schedule("digest", **_held("m-gone"))])

    assert backend.forwarded == [[]]
    assert report.errors == ["schedule 'digest' (row 0): media m-gone is unknown, expired or not yours"]


async def test_a_restored_schedule_settles_its_claims_only_where_the_backend_wrote_it(
    backend: _ScheduleBackend, media: SimpleNamespace
) -> None:
    backend.outcome = {1: "error", 2: "existing"}
    rows = [_schedule(name, **_held(f"m-{name}")) for name in ("written", "refused", "existing")]

    report = await schedules_section._import_schedules(rows)

    assert media.checked == [("agent", "helper", "alice")] * 3
    assert media.claimed == [
        ("schedule", "written", ["m-written"]),
        ("schedule", "refused", ["m-refused"]),
        ("schedule", "existing", ["m-existing"]),
    ]
    assert media.settled == [("schedule", "written", ["m-written"])]
    assert media.dropped == [("schedule", "refused", ["m-refused"]), ("schedule", "existing", ["m-existing"])]
    assert report.created == 1


async def test_a_restored_schedule_the_backend_did_not_write_leaves_the_claim_its_stored_namesake_made(
    backend: _ScheduleBackend, media: SimpleNamespace
) -> None:
    backend.outcome = {0: "existing"}
    media.standing.add("m-stored")

    await schedules_section._import_schedules([_schedule("existing", **_held("m-stored", "m-new"))])

    assert media.dropped == [("schedule", "existing", ["m-new"])]
    assert media.settled == []


async def test_a_schedule_restore_whose_backend_write_fails_drops_every_row_s_claims(
    backend: _ScheduleBackend, media: SimpleNamespace
) -> None:
    backend.failure = ConnectionError("backend unreachable")
    rows = [_schedule(name, **_held(f"m-{name}")) for name in ("first", "second")]

    with pytest.raises(ConnectionError, match=r"^backend unreachable$"):
        await schedules_section._import_schedules(rows)

    assert media.dropped == [("schedule", "first", ["m-first"]), ("schedule", "second", ["m-second"])]
    assert (media.settled, media.released) == ([], [])


async def test_a_schedule_restored_over_a_stored_one_releases_what_that_one_held(
    backend: _ScheduleBackend, media: SimpleNamespace, schedule_store: FakeScheduleStore
) -> None:
    schedule_store.records = [ScheduleRecord.model_validate(_schedule("digest", **_held("m-old", "m-kept")))]

    with import_mode("overwrite"):
        report = await schedules_section._import_schedules([_schedule("digest", **_held("m-kept"))])

    assert report.errors == []
    assert media.marked == media.released == [("schedule", "digest", "m-old")]
    assert media.kept == []


async def test_a_schedule_restore_that_writes_no_row_over_a_stored_one_keeps_what_that_one_holds(
    backend: _ScheduleBackend, media: SimpleNamespace, schedule_store: FakeScheduleStore
) -> None:
    schedule_store.records = [
        ScheduleRecord.model_validate(_schedule(name, **_held(f"m-{name}"))) for name in ("refused", "written")
    ]
    rows = [_schedule(name, **_held()) for name in ("refused", "written")]
    backend.outcome = {0: "error"}
    with import_mode("overwrite"):
        await schedules_section._import_schedules(rows)
    assert media.marked == [("schedule", "refused", "m-refused"), ("schedule", "written", "m-written")]
    assert (media.kept, media.released) == (["m-refused"], [("schedule", "written", "m-written")])

    media.kept.clear()
    media.released.clear()
    backend.failure = ConnectionError("backend unreachable")
    with import_mode("overwrite"), pytest.raises(ConnectionError, match=r"^backend unreachable$"):
        await schedules_section._import_schedules(rows)
    assert (media.kept, media.released) == (["m-refused", "m-written"], [])


async def test_a_schedule_restore_that_fails_after_the_backend_s_write_answers_what_was_written(
    backend: _ScheduleBackend,
    media: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    schedule_store: FakeScheduleStore,
) -> None:
    async def lost(kind: str, record_id: str, claims: RecordClaims) -> None:
        raise ConnectionError("media store lost")

    monkeypatch.setattr(schedule_input_restore, "settle_record_claims", lost)
    schedule_store.records = [ScheduleRecord.model_validate(_schedule("digest", **_held("m-old")))]
    backend.outcome = {1: "error"}
    media.lost.add("m-gone")
    rows = [
        _schedule("gone", **_held("m-gone")),
        _schedule("digest", **_held("m-new")),
        _schedule("refused", **_held()),
    ]
    registry = BackupRegistry()
    schedules_section.register_schedules_backup_section(registry)

    with import_mode("overwrite"):
        report = await registry.import_section("schedules", rows)

    assert (report.created, report.skipped) == (1, 2)
    assert [error.split(":")[0] for error in report.errors] == [
        "schedule 'gone' (row 0)",
        "schedule 'refused' (row 2)",
        "media store lost",
    ]


# -- an agent target checked as its owner's, the administrator restoring --------------------------


class _Templates:
    """The agent templates' ownership records and active bodies by name."""

    def __init__(self) -> None:
        self.records: dict[str, AgentTemplateOwnership] = {}

    async def ownership(self, name: str) -> AgentTemplateOwnership:
        return self.records[name]

    async def active(self, name: str) -> tuple[int, Any]:
        return 1, SimpleNamespace(kind="scripted")


@pytest.fixture
def restoring_admin(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Templates]:
    """Access control on, an administrator bound, the target checked by the one check; media claims pass through."""
    templates = _Templates()
    monkeypatch.setattr(template_reach, "agent_template_store", lambda: templates)
    monkeypatch.setattr(record_target, "agent_template_store", lambda: templates)
    set_ownership_gate(monkeypatch, enable=True)

    async def claimed(kind: str, record_id: str, media_ids: list[str], *, principal: str) -> RecordClaims:
        return RecordClaims(made=tuple(media_ids), settles=tuple(media_ids))

    async def passed(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(record_target, "refuse_unread_attachments", passed)
    monkeypatch.setattr(record_target, "claim_record_media", claimed)
    monkeypatch.setattr(record_target, "drop_record_claims", passed)
    for module in (record_target, schedule_input_restore):
        monkeypatch.setattr(module, "settle_record_claims", passed)
    monkeypatch.setattr(record_target, "release_owned_media", passed)
    with bound_caller_identity("root", is_admin=True):
        yield templates


_ALICE_S = AgentTemplateOwnership(owner="alice")
_ROOT_S = AgentTemplateOwnership(owner="root")
_FOREIGN = "agent helper is not yours or does not exist"


async def test_a_hook_at_its_owner_s_private_template_restores_under_an_administrator(
    store, restoring_admin: _Templates
) -> None:
    restoring_admin.records["helper"] = _ALICE_S

    report = await webhooks_section._import_webhooks(_hooks(_hook("beacon")))

    assert (report.errors, report.created) == ([], 1)
    assert set(await store.manager.list_hooks()) == {"beacon"}


async def test_a_hook_at_a_template_only_the_administrator_reaches_is_refused(
    store, restoring_admin: _Templates
) -> None:
    restoring_admin.records["helper"] = _ROOT_S

    report = await webhooks_section._import_webhooks(_hooks(_hook("beacon")))

    assert report.errors == [f"hook 'beacon': {_FOREIGN}"]
    assert await store.manager.list_hooks() == {}


async def test_a_schedule_at_its_owner_s_private_template_restores_under_an_administrator(
    backend: _ScheduleBackend, restoring_admin: _Templates
) -> None:
    restoring_admin.records["helper"] = _ALICE_S
    row = _schedule("digest", **_held())

    report = await schedules_section._import_schedules([row])

    assert (report.errors, backend.forwarded) == ([], [[row]])


async def test_a_schedule_at_a_template_only_the_administrator_reaches_is_refused(
    backend: _ScheduleBackend, restoring_admin: _Templates
) -> None:
    restoring_admin.records["helper"] = _ROOT_S

    report = await schedules_section._import_schedules([_schedule("digest", **_held())])

    assert backend.forwarded == [[]]
    assert report.errors == [f"schedule 'digest' (row 0): {_FOREIGN}"]
