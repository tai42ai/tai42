"""The tool-rename referee seam and the platform-internal referees.

Covers the ``ToolRenameRefereeRegistry`` body behind
``app.tools.register_rename_referee`` (register / duplicate-raise / snapshot / reset),
the facet round-trip, and each platform-internal referee answering the rename gate on a
LIVE reference: a schedule firing the name, a hook targeting it, a conversation route
pointing at it, a tool-extensions map entry carrying it, a parked interaction whose
resume continuation is it, and a setting whose value calls it (asked on a delete too).
The parks referee walks the FULL ``pending:expiry`` index — a target park seeded BEYOND
the ``list_pending`` cap is still found, proving the referee never inherits that audit's
500-member ceiling.

Generic fixtures only (echo / alerts / acme). A referee raising is a LOUD failure the
rename gate must never swallow — asserted at the seam.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRecord
from tai42_contract.interactions import AnswerFormat, InteractionRequest
from tai42_contract.tools import ReferenceHolder, ToolRenameReferee
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance, tool_rename_referees
from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions.store.reads import _PENDING_LIST_DEFAULT_LIMIT
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.rename_referees import ToolRenameRefereeRegistry

from .._fakes.stored_settings import serve_stored_settings
from .._fakes.templated_setting import HANDLER_ENV, prompted_settings_registered
from .._interactions_store import configure_interactions_store
from .._process_app import run_in_app_context

# -- registry ----------------------------------------------------------------


def _every_park(_request: InteractionRequest) -> bool:
    return True


async def _empty(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {}


async def _holder(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {name: [ReferenceHolder(kind="hook", tag="hooks", name="h", summary="hook 'h'")] for name in names}


async def _ask(referee: ToolRenameReferee, name: str) -> list[ReferenceHolder]:
    """``referee``'s holders of ``name`` alone; a name it leaves out has none."""
    answer = await referee(frozenset({name}))
    assert set(answer) <= {name}
    return answer.get(name, [])


def test_registry_collects_and_snapshots() -> None:
    reg = ToolRenameRefereeRegistry()
    assert reg.all() == []
    reg.register(_empty)
    reg.register(_holder)
    assert reg.all() == [_empty, _holder]
    # ``all()`` is a snapshot copy — mutating it never touches the registry.
    reg.all().clear()
    assert reg.all() == [_empty, _holder]


def test_registry_rejects_duplicate_provider() -> None:
    reg = ToolRenameRefereeRegistry()
    reg.register(_empty)
    with pytest.raises(ValueError, match="already registered"):
        reg.register(_empty)


def test_registry_reset_clears() -> None:
    reg = ToolRenameRefereeRegistry()
    reg.register(_empty)
    reg.reset()
    assert reg.all() == []


# The facet round-trip (``app.tools.register_rename_referee`` / ``rename_referees()``)
# is exercised through a live app in ``tests/operations/test_rename_referees_ops.py``,
# where a booted ``app_context`` guarantees a serving core for the facet to forward to.


# -- platform referee: schedules ---------------------------------------------


# The referee reads each schedule's fired tool from the exported ``ScheduleRecord.tool`` —
# the backend splits it out of its own tool-name key, whatever that key is — so an
# OPERATOR-NAMED schedule (a name outside the derived ``<tool>_<hex>`` convention) that
# fires the renamed tool is caught, not silently missed.
_BACKEND_OWN_TOOL_KEY = "fake_backend_target"


def _record(name: str, tool: str, *, paused: bool = False) -> ScheduleRecord:
    return ScheduleRecord(
        name=name,
        tool=tool,
        kwargs={"to": "x"},
        cadence=IntervalCadence(every=30.0),
        paused=paused,
        ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
    )


async def test_schedule_referee_blocks_on_operator_named_schedule(monkeypatch) -> None:
    """An operator-named schedule (name NOT following ``<tool>_<hex>``) firing ``echo``
    blocks a rename of ``echo``; a paused such schedule counts too (it is resumable);
    a schedule firing a different tool does not."""

    async def fake_export() -> list[ScheduleRecord]:
        return [
            _record("nightly-cleanup", "echo"),  # operator-named, fires echo -> blocks
            _record("weekly-digest", "echo", paused=True),  # paused but resumable -> blocks
            _record("echo_0123456789ab", "alerts"),  # echo-shaped NAME but fires alerts -> no block
            _record("alerts-run", "alerts"),  # unrelated tool -> no block
        ]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    holders = await _ask(tool_rename_referees._schedule_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="schedule",
            tag="schedules",
            name="nightly-cleanup",
            summary="schedule 'nightly-cleanup'",
            owned_kind="schedules",
        ),
        ReferenceHolder(
            kind="schedule",
            tag="schedules",
            name="weekly-digest",
            summary="schedule 'weekly-digest'",
            owned_kind="schedules",
        ),
    ]


async def test_schedule_referee_answers_every_asked_name_from_one_export(monkeypatch) -> None:
    exports: list[None] = []

    async def fake_export() -> list[ScheduleRecord]:
        exports.append(None)
        return [_record("nightly", "echo"), _record("hourly", "alerts"), _record("weekly", "other")]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    answer = await tool_rename_referees._schedule_referee(frozenset({"echo", "alerts", "unused"}))
    assert answer == {
        "echo": [
            ReferenceHolder(
                kind="schedule", tag="schedules", name="nightly", summary="schedule 'nightly'", owned_kind="schedules"
            )
        ],
        "alerts": [
            ReferenceHolder(
                kind="schedule", tag="schedules", name="hourly", summary="schedule 'hourly'", owned_kind="schedules"
            )
        ],
    }
    assert len(exports) == 1


async def test_schedule_referee_reads_the_tool_field_whatever_the_backend_key(monkeypatch) -> None:
    """The record's kwargs carry no tool-name key at all (the backend split its own,
    non-default key out); the referee reads ``tool``."""

    async def fake_export() -> list[ScheduleRecord]:
        record = _record("nightly", "echo")
        assert _BACKEND_OWN_TOOL_KEY not in record.kwargs
        assert "backend_tool_name" not in record.kwargs
        return [record]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    assert await _ask(tool_rename_referees._schedule_referee, "echo") == [
        ReferenceHolder(
            kind="schedule", tag="schedules", name="nightly", summary="schedule 'nightly'", owned_kind="schedules"
        )
    ]


async def test_schedule_referee_empty_when_no_match(monkeypatch) -> None:
    async def fake_export() -> list[ScheduleRecord]:
        return [_record("alerts-run", "alerts"), _record("echoes", "echoish")]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    assert await _ask(tool_rename_referees._schedule_referee, "echo") == []


async def test_schedule_referee_feature_off_is_empty(monkeypatch) -> None:
    from tai42_skeleton.operations import NotSupportedError

    async def fake_export() -> list[ScheduleRecord]:
        raise NotSupportedError("schedules off")

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    assert await _ask(tool_rename_referees._schedule_referee, "echo") == []


async def test_schedule_referee_raises_when_export_tool_absent_with_markers_present(monkeypatch) -> None:
    """The backend is installed (marker tools present) but registers no
    ``backend_export_schedules``: its schedules' dispatch targets cannot be read, so the
    rename is blocked LOUDLY — never a silent "no holders"."""
    from tai42_skeleton.tools.binding import UnknownToolError

    async def fake_export() -> list[ScheduleRecord]:
        raise UnknownToolError("backend_export_schedules")

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    with pytest.raises(RuntimeError, match="registers no 'backend_export_schedules'"):
        await _ask(tool_rename_referees._schedule_referee, "echo")


async def test_schedule_referee_propagates_an_unreadable_export(monkeypatch) -> None:
    """An export that is not ``list[ScheduleRecord]`` fails inside ``export_schedules_raw``;
    the referee lets it propagate, so the rename is blocked loudly."""
    from tai42_skeleton.operations import OperationFailedError

    async def fake_export() -> list[ScheduleRecord]:
        raise OperationFailedError("records that are not ScheduleRecord")

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    with pytest.raises(OperationFailedError):
        await _ask(tool_rename_referees._schedule_referee, "echo")


# -- platform referee: hooks -------------------------------------------------


async def test_hook_referee_blocks_on_matching_tool(monkeypatch) -> None:
    hooks: dict[str, object] = {
        "h1": SimpleNamespace(name="alerts-hook", tool="echo"),
        "h2": SimpleNamespace(name="other-hook", tool="alerts"),
    }

    async def fake_list_hooks() -> dict[str, object]:
        return hooks

    import tai42_skeleton.hooks.cache as hooks_cache

    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=fake_list_hooks))
    holders = await _ask(tool_rename_referees._hook_referee, "echo")
    assert holders == [
        ReferenceHolder(kind="hook", tag="hooks", name="alerts-hook", summary="hook 'alerts-hook'", owned_kind="hooks")
    ]


# -- platform referee: conversation routes -----------------------------------


async def test_conversation_route_referee_blocks_on_tool_target(monkeypatch) -> None:
    routes: dict[str, object] = {
        "r1": SimpleNamespace(route_name="acme-route", target_kind="tool", target_name="echo"),
        "r2": SimpleNamespace(route_name="agent-route", target_kind="agent", target_name="echo"),
        "r3": SimpleNamespace(route_name="other-route", target_kind="tool", target_name="alerts"),
    }

    async def fake_list_routes() -> tuple[dict[str, object], int]:
        return routes, 0

    import tai42_skeleton.conversations as conversations_mod

    monkeypatch.setattr(
        conversations_mod, "get_conversations_manager", lambda: SimpleNamespace(list_routes=fake_list_routes)
    )
    holders = await _ask(tool_rename_referees._conversation_route_referee, "echo")
    # Only the tool-kind route targeting the name blocks; an agent-kind route with the
    # same target_name does not.
    assert holders == [
        ReferenceHolder(
            kind="conversation route",
            tag="conversations",
            name="acme-route",
            summary="conversation route 'acme-route'",
            owned_kind="routes",
        )
    ]


# -- platform referee: tool extensions ---------------------------------------


def _fake_app_with_extensions(tool_extensions: dict[str, object]):
    return SimpleNamespace(admin=SimpleNamespace(live_manifest_typed=SimpleNamespace(tool_extensions=tool_extensions)))


async def test_tool_extensions_referee_blocks_on_map_entry(monkeypatch) -> None:
    monkeypatch.setattr(instance, "_app", _fake_app_with_extensions({"echo": [["ext-a"]]}))
    assert await _ask(tool_rename_referees._tool_extensions_referee, "echo") == [
        ReferenceHolder(
            kind="tool extensions", tag="extensions", name="echo", summary="tool-extensions map entry for 'echo'"
        )
    ]


async def test_tool_extensions_referee_empty_when_absent(monkeypatch) -> None:
    monkeypatch.setattr(instance, "_app", _fake_app_with_extensions({"alerts": [["ext-a"]]}))
    assert await _ask(tool_rename_referees._tool_extensions_referee, "echo") == []


# -- platform referee: parked interactions -----------------------------------


def _park(store: InteractionStore, *, iid: str, gid: str, continuation_tool: str, expiry_at: datetime):
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry_at,
        mode="async",
        continuation_tool=continuation_tool,
        continuation_identity="svc-key",
        expiry_at=expiry_at,
    )


async def test_parked_referee_walks_full_index_beyond_list_pending_cap(fake_redis, monkeypatch) -> None:
    """A park resuming into the renamed tool must block even when it sits BEYOND the
    ``list_pending`` default cap: seed ``_PENDING_LIST_DEFAULT_LIMIT`` filler parks at the
    soonest deadlines and the ONE target park at the latest, so a capped scan would list
    only the filler and miss the target. The referee walks the whole ``pending:expiry``
    index and finds it; ``list_pending`` (capped, and omitting ``continuation_tool``)
    demonstrably does not."""
    configure_interactions_store(monkeypatch)
    reset_all_settings()

    store = InteractionStore("interactions:")
    now = datetime.now(UTC)
    # Filler parks at the soonest deadlines (ranks 0..cap-1), none naming the tool.
    for i in range(_PENDING_LIST_DEFAULT_LIMIT):
        await store.add(
            fake_redis,
            _park(
                store,
                iid=f"filler-{i}",
                gid=f"g-{i}",
                continuation_tool="other_tool",
                expiry_at=now + timedelta(minutes=1 + i),
            ),
            idle_ttl=86400,
        )
    # The target park at the LATEST deadline — rank == cap, one past the ceiling.
    target_expiry = now + timedelta(days=365)
    await store.add(
        fake_redis,
        _park(store, iid="target", gid="g-target", continuation_tool="echo", expiry_at=target_expiry),
        idle_ttl=86400,
    )

    # The capped audit misses the target (it is one rank past the ceiling).
    listed = {item["interaction_id"] for item in await store.list_pending(fake_redis, now=now, readable=_every_park)}
    assert "target" not in listed
    assert len(listed) == _PENDING_LIST_DEFAULT_LIMIT

    # The full walk sees every park's continuation, including the beyond-cap target.
    tools = await store.parked_continuation_tools(fake_redis)
    assert len(tools) == _PENDING_LIST_DEFAULT_LIMIT + 1
    assert "echo" in tools

    # The referee, reading through the store's client seam, blocks on the target park.
    import tai42_kit.clients as kit_clients

    monkeypatch.setattr(kit_clients, "client_ctx", client_ctx_yielding(fake_redis))
    holders = await _ask(tool_rename_referees._parked_interaction_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="parked interactions",
            tag="interactions",
            name="echo",
            locator={"count": 1},
            summary="1 parked interaction park resuming into 'echo'",
        )
    ]
    # A name no park resumes into draws no objection.
    assert await _ask(tool_rename_referees._parked_interaction_referee, "alerts") == []


async def test_parked_referee_blocks_on_answered_continuation_awaiting_redelivery(fake_redis, monkeypatch) -> None:
    """An ANSWERED (or expired) park is removed from ``pending:expiry`` and lives only in
    the durable ``continuation:due`` outbox the reaper still re-fires as
    ``run_tool(<tool>)``. That tool is a live holder a walk of ``pending:expiry`` alone
    misses, so a rename landing between answer and redelivery would strand the continuation.
    Seed the outbox record alone (NO ``pending:expiry`` membership) and prove the referee,
    unioning both indices, blocks the rename."""
    configure_interactions_store(monkeypatch)
    reset_all_settings()

    store = InteractionStore("interactions:")
    # The post-answer, pre-redelivery state: a continuation-due record (tool="echo") and
    # its index member, with nothing in pending:expiry.
    await fake_redis.hset(
        store.continuation_due_key("answered-1"),
        mapping={
            "tool": "echo",
            "identity": "svc-key",
            "fingerprint": "",
            "answer": '"ok"',
            "answered_by": "alice",
            "attempts": "0",
        },
    )
    await fake_redis.zadd(store.continuation_due_index_key, {"answered-1": 0})

    # The pending-only walk sees nothing; the outbox walk surfaces the answered tool.
    assert await store.parked_continuation_tools(fake_redis) == []
    assert await store.continuation_due_tools(fake_redis) == ["echo"]

    import tai42_kit.clients as kit_clients

    monkeypatch.setattr(kit_clients, "client_ctx", client_ctx_yielding(fake_redis))
    holders = await _ask(tool_rename_referees._parked_interaction_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="answered continuations",
            tag="interactions",
            name="echo",
            locator={"count": 1},
            summary="1 answered continuation awaiting redelivery into 'echo'",
        )
    ]
    # A name no continuation resumes into draws no objection.
    assert await _ask(tool_rename_referees._parked_interaction_referee, "alerts") == []


async def test_continuation_due_tools_raises_on_torn_record(fake_redis, monkeypatch) -> None:
    """A continuation-due member whose record hash TTL-expired is genuinely gone and is
    skipped; a PRESENT record missing its ``tool`` field is torn and raises loudly — never
    a silent drop that would let a stranding rename through."""
    configure_interactions_store(monkeypatch)
    reset_all_settings()

    store = InteractionStore("interactions:")
    # A member with no backing record hash (TTL-expired) — skipped, not raised.
    await fake_redis.zadd(store.continuation_due_index_key, {"gone-1": 0})
    assert await store.continuation_due_tools(fake_redis) == []

    # A present-but-torn record (no 'tool' field) — raises.
    await fake_redis.hset(store.continuation_due_key("torn-1"), mapping={"identity": "svc-key", "attempts": "0"})
    await fake_redis.zadd(store.continuation_due_index_key, {"torn-1": 0})
    with pytest.raises(RuntimeError, match="no 'tool' field"):
        await store.continuation_due_tools(fake_redis)


async def test_parked_referee_feature_off_is_empty(monkeypatch) -> None:
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    reset_all_settings()
    assert await _ask(tool_rename_referees._parked_interaction_referee, "echo") == []


# -- states referee ----------------------------------------------------------


def _outstanding(monkeypatch, rows: list[tuple[int, str]]) -> list[list[str]]:
    """Patch the store's outstanding-save read: ``rows`` sit under ``tool/echo``; records each ask's target keys."""
    import tai42_skeleton.states.store as states_store
    from tai42_skeleton.states.outbox.keys import target_key

    asked: list[list[str]] = []
    echo = target_key("tool", "echo")

    async def _read(self, targets: list[str]) -> list[tuple[int, str, list[str], list[str]]]:
        asked.append(list(targets))
        return [(row_id, status, ["k"], [echo]) for row_id, status in rows] if echo in targets else []

    monkeypatch.setattr(states_store.PostgresStatesStore, "outbox_outstanding_on_targets", _read)
    return asked


def _counts(monkeypatch, counts: dict[str, int]) -> list[list[str]]:
    """Patch the store's record count: ``counts`` per ``tool`` target name; records each ask's names."""
    import tai42_skeleton.states.store as states_store

    asked: list[list[str]] = []

    async def _count(self, target_kind: str, target_names: list[str]) -> dict[str, int]:
        assert target_kind == "tool"
        asked.append(list(target_names))
        return {name: counts[name] for name in target_names if name in counts}

    monkeypatch.setattr(states_store.PostgresStatesStore, "count_records_for_targets", _count)
    return asked


async def test_states_referee_blocks_on_records_under_the_tool_target(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [])
    _counts(monkeypatch, {"echo": 3})
    holders = await _ask(tool_rename_referees._states_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="state records",
            tag="states",
            name="echo",
            locator={"count": 3},
            summary="3 state records under target tool/echo",
        )
    ]
    assert await _ask(tool_rename_referees._states_referee, "other") == []


async def test_states_referee_reads_every_asked_name_in_two_statements(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db
    from tai42_skeleton.states.outbox.keys import target_key

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    outstanding_asks = _outstanding(monkeypatch, [(4, "pending")])
    count_asks = _counts(monkeypatch, {"alerts": 2})
    answer = await tool_rename_referees._states_referee(frozenset({"echo", "alerts", "other"}))
    assert {name: [holder.summary for holder in holders] for name, holders in answer.items()} == {
        "alerts": ["2 state records under target tool/alerts"],
        "echo": ["pending state save 4 under target tool/echo is not applied yet"],
    }
    assert outstanding_asks == [[target_key("tool", name) for name in ("alerts", "echo", "other")]]
    assert count_asks == [["alerts", "echo", "other"]]


async def test_states_referee_names_each_outstanding_save_and_applies_none(monkeypatch) -> None:
    """Each outstanding save under the target is a ``pending save`` holder worded by its status; the
    referee only reads, so nothing is drained or applied."""
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [(4, "failed"), (7, "pending"), (9, "calls"), (12, "running")])
    _counts(monkeypatch, {})

    async def _no_drain(*_args: object) -> None:
        raise AssertionError("a referee never drains a target")

    monkeypatch.setattr(instance, "_app", SimpleNamespace(states=SimpleNamespace(drain_target_saves=_no_drain)))
    holders = await _ask(tool_rename_referees._states_referee, "echo")
    assert [(holder.kind, holder.name, holder.locator) for holder in holders] == [
        ("pending save", "4", {"status": "failed"}),
        ("pending save", "7", {"status": "pending"}),
        ("pending save", "9", {"status": "calls"}),
        ("pending save", "12", {"status": "running"}),
    ]
    assert [holder.summary for holder in holders] == [
        "failed pending state save 4 holds writes under target tool/echo; an operator must retry or discard it",
        "pending state save 7 under target tool/echo is not applied yet",
        "pending state save 9 under target tool/echo is still running its deferred calls",
        "pending state save 12 under target tool/echo is still running its deferred calls",
    ]


async def test_states_referee_raises_on_an_unknown_save_status(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [(5, "mystery")])
    _counts(monkeypatch, {})
    with pytest.raises(ValueError, match="unknown status 'mystery'"):
        await _ask(tool_rename_referees._states_referee, "echo")


async def test_states_referee_singular_record_wording(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [])
    _counts(monkeypatch, {"echo": 1})
    holders = await _ask(tool_rename_referees._states_referee, "echo")
    assert [holder.summary for holder in holders] == ["1 state record under target tool/echo"]


async def test_states_referee_feature_off_is_empty(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: False)
    assert await _ask(tool_rename_referees._states_referee, "echo") == []


def _registered_referees(monkeypatch) -> tuple[list, list]:
    """The rename and the delete referees ``register_platform_tool_referees`` arms, in that order."""
    rename: list = []
    delete: list = []
    fake_app = SimpleNamespace(
        tools=SimpleNamespace(register_rename_referee=rename.append, register_delete_referee=delete.append)
    )
    monkeypatch.setattr(tool_rename_referees, "tai42_app", fake_app)
    tool_rename_referees.register_platform_tool_referees()
    return rename, delete


def test_states_referee_is_registered(monkeypatch) -> None:
    # The platform arms the states referee alongside the other in-house holders, so a
    # rename gate consults it by construction.
    rename, _delete = _registered_referees(monkeypatch)
    assert tool_rename_referees._states_referee in rename


# -- platform referee: settings ----------------------------------------------


_CALLS_MANIFEST = {
    "tools": [
        {"title": "calls", "module": "tests.tools._template_slot_fixtures", "include": ["render_items", "call_with"]}
    ],
}


def _setting_holder(tool: str, site: str) -> ReferenceHolder:
    return holder_kinds.SETTING.holder(
        name=HANDLER_ENV,
        locator={"site": site},
        summary=f"setting {HANDLER_ENV!r} names {tool!r} at {site}",
    )


def _ask_settings(monkeypatch, value: dict, names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """The settings referee's answer for ``names`` over the handler setting stored as ``value``."""
    answers: list[dict[str, list[ReferenceHolder]]] = []

    async def body() -> None:
        answers.append(await tool_rename_referees._settings_referee(names))

    with prompted_settings_registered():
        serve_stored_settings(monkeypatch, {HANDLER_ENV: json.dumps(value)})
        run_in_app_context(_CALLS_MANIFEST, body)
    return answers[0]


def test_settings_referee_holds_the_tool_a_handler_setting_calls(monkeypatch) -> None:
    value = {"tool": "render_items", "tool_kwargs": {"items": []}}
    assert _ask_settings(monkeypatch, value, frozenset({"render_items"})) == {
        "render_items": [_setting_holder("render_items", "handler")]
    }


def test_settings_referee_answers_nothing_for_a_tool_no_setting_names(monkeypatch) -> None:
    value = {"tool": "render_items", "tool_kwargs": {"items": []}}
    assert _ask_settings(monkeypatch, value, frozenset({"call_with"})) == {}


def test_settings_referee_holds_a_tool_composed_inside_the_setting_s_kwargs_at_the_nested_site(monkeypatch) -> None:
    value = {"tool": "call_with", "tool_kwargs": {"tool": "render_items", "tool_kwargs": {"items": []}}}
    assert _ask_settings(monkeypatch, value, frozenset({"render_items"})) == {
        "render_items": [_setting_holder("render_items", "handler > tool_kwargs")]
    }


async def test_settings_referee_propagates_a_malformed_value_naming_the_setting(monkeypatch) -> None:
    with prompted_settings_registered():
        serve_stored_settings(monkeypatch, {HANDLER_ENV: json.dumps({"tool": 1})})
        with pytest.raises(ValueError, match=f"^setting {HANDLER_ENV} is not a valid value: "):
            await tool_rename_referees._settings_referee(frozenset({"render_items"}))


def test_settings_referee_is_asked_on_a_rename_and_on_a_delete(monkeypatch) -> None:
    rename, delete = _registered_referees(monkeypatch)
    assert tool_rename_referees._settings_referee in rename
    assert tool_rename_referees._settings_referee in delete
