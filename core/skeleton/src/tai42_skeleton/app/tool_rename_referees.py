"""The platform's tool-rename referees: the in-house holders of a tool name a rename moves.

Armed skeleton-side at boot, every epoch (never through the public ``register_rename_referee``
seam; they are not plugins). Asked once for every tool name a rename moves, each referee
answers, keyed by name, one :class:`~tai42_contract.tools.ReferenceHolder` per live reference
it still has on that name: a schedule firing it, a hook targeting it, a conversation route
pointing at it, a tool-extensions map entry carrying it, a parked interaction whose resume
continuation is it, a pending state save under it, state records keyed under it as a
``tool`` subject target, or a setting whose value calls it. The settings referee is also asked
on a delete. Every referee only reads (the rename and delete previews call them). An empty
answer is no objection; a raising referee fails the gate loudly: an unreadable holder store
must never let a stranding rename through.

The feature-OFF case is not an error: a referee whose backing store is unconfigured has no
holders and returns an empty answer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from tai42_contract.app import tai42_app
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.tools import holder_kinds


def _by_name(pairs: Iterable[tuple[str, ReferenceHolder]]) -> dict[str, list[ReferenceHolder]]:
    """``(held name, holder)`` pairs grouped by held name, each group in the pairs' order."""
    holders: dict[str, list[ReferenceHolder]] = {}
    for name, holder in pairs:
        holders.setdefault(name, []).append(holder)
    return holders


async def _schedule_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    # Read every schedule's fired tool from the cross-backend export surface
    # (``backend_export_schedules``), whose ``ScheduleRecord`` rows name it in ``tool`` — the
    # backend splits its own tool-name key out of the stored job. This catches EVERY schedule
    # that fires a tool, including operator-named ones, not only the platform's derived
    # ``<tool>_<hex>`` name convention.
    from tai42_skeleton.operations import NotSupportedError
    from tai42_skeleton.operations.schedules import export_schedules_raw
    from tai42_skeleton.tools.binding import UnknownToolError

    try:
        records = await export_schedules_raw()
    except NotSupportedError:
        # Feature-off: no scheduling backend is installed, so there are no holders.
        return {}
    except UnknownToolError as exc:
        # Markers present but the backend registers no export tool: its schedules' dispatch
        # targets cannot be read, so a stranding rename cannot be ruled out — block loudly,
        # never a silent miss.
        raise RuntimeError(
            f"schedule referee: scheduling backend registers no {exc.tool_name!r}; schedule holders "
            "cannot be verified, rename blocked"
        ) from exc
    # A paused (``paused: true``) schedule is resumable, so it is a live strandable
    # reference and counts exactly like a running one.
    return _by_name(
        (
            record.tool,
            holder_kinds.SCHEDULE.holder(name=record.name, summary=f"schedule {record.name!r}"),
        )
        for record in records
        if record.tool in names
    )


async def _hook_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.hooks.cache import get_hooks_manager

    hooks = await get_hooks_manager().list_hooks()
    return _by_name(
        (params.tool, holder_kinds.HOOK.holder(name=params.name, summary=f"hook {params.name!r}"))
        for params in hooks.values()
        if params.tool in names
    )


async def _conversation_route_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.conversations import get_conversations_manager
    from tai42_skeleton.operations import NotSupportedError

    try:
        routes, _ = await get_conversations_manager().list_routes()
    except NotSupportedError:
        # A backend without the routes capability holds no routes — no objection.
        return {}
    return _by_name(
        (
            route.target_name,
            holder_kinds.CONVERSATION_ROUTE.holder(
                name=route.route_name,
                summary=f"conversation route {route.route_name!r}",
            ),
        )
        for route in routes.values()
        if route.target_kind == "tool" and route.target_name in names
    )


async def _tool_extensions_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.app import instance

    tool_extensions = instance.app.admin.live_manifest_typed.tool_extensions
    return {
        name: [holder_kinds.TOOL_EXTENSIONS.holder(name=name, summary=f"tool-extensions map entry for {name!r}")]
        for name in sorted(names)
        if tool_extensions.get(name)
    }


async def _parked_interaction_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_kit.clients import client_ctx
    from tai42_kit.clients.impl.redis import RedisClient

    from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
    from tai42_skeleton.interactions.store import InteractionStore

    if not interactions_store_configured():
        return {}
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        # BOTH live holder indices, each walked in FULL (never the capped list_pending):
        # an OPEN park still in pending:expiry, AND an answered/expired park whose durable
        # continuation-due record the reaper still re-fires as run_tool(<tool>). A park
        # resolves out of the first index into the second on answer/expiry, so a rename
        # landing in that window would strand the continuation unless both are counted.
        parked = Counter(tool for tool in await store.parked_continuation_tools(r) if tool in names)
        due = Counter(tool for tool in await store.continuation_due_tools(r) if tool in names)
    holders: dict[str, list[ReferenceHolder]] = {}
    for name in sorted(names):
        held: list[ReferenceHolder] = []
        if open_count := parked[name]:
            parks = "park" if open_count == 1 else "parks"
            held.append(
                holder_kinds.PARKED_INTERACTIONS.holder(
                    name=name,
                    locator={"count": open_count},
                    summary=f"{open_count} parked interaction {parks} resuming into {name!r}",
                )
            )
        if due_count := due[name]:
            continuations = "continuation" if due_count == 1 else "continuations"
            held.append(
                holder_kinds.ANSWERED_CONTINUATIONS.holder(
                    name=name,
                    locator={"count": due_count},
                    summary=f"{due_count} answered {continuations} awaiting redelivery into {name!r}",
                )
            )
        if held:
            holders[name] = held
    return holders


async def _states_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    # A ``tool`` target renamed would strand every state record keyed under it — the
    # subject scope ``(tool, <name>)`` no longer names a live target — and every pending
    # save still outstanding under it. A read: nothing is applied, so the preview and the gate
    # see the same holders. Every asked name is read in the same two statements. Feature-off
    # (the states component's database unbound) holds none.
    from tai42_skeleton.states.db import states_store_configured
    from tai42_skeleton.states.outbox.keys import target_key
    from tai42_skeleton.states.store import PostgresStatesStore

    if not states_store_configured():
        return {}
    store = PostgresStatesStore()
    ordered = sorted(names)
    outstanding = await store.outbox_outstanding_on_targets([target_key("tool", name) for name in ordered])
    counts = await store.count_records_for_targets("tool", ordered)
    holders: dict[str, list[ReferenceHolder]] = {}
    for name in ordered:
        where = f"target tool/{name}"
        key = target_key("tool", name)
        held = [
            holder_kinds.PENDING_SAVE.holder(
                name=str(row_id),
                locator={"status": status},
                summary=_pending_save_summary(row_id, status, where),
            )
            for row_id, status, _keys, row_targets in outstanding
            if key in row_targets
        ]
        count = counts.get(name, 0)
        if count:
            records = "record" if count == 1 else "records"
            held.append(
                holder_kinds.STATE_RECORDS.holder(
                    name=name,
                    locator={"count": count},
                    summary=f"{count} state {records} under target tool/{name}",
                )
            )
        if held:
            holders[name] = held
    return holders


def _pending_save_summary(row_id: int, status: str, where: str) -> str:
    if status == "failed":
        return f"failed pending state save {row_id} holds writes under {where}; an operator must retry or discard it"
    if status in ("calls", "running"):
        return f"pending state save {row_id} under {where} is still running its deferred calls"
    if status == "pending":
        return f"pending state save {row_id} under {where} is not applied yet"
    raise ValueError(f"pending state save {row_id} under {where} has an unknown status {status!r}")


async def _settings_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    # The settings the deployment holds, read through the reader the settings write checks, so
    # what a write refuses to store and what a rename or delete refuses to strand are one list.
    # Settings have no off state; a value the platform cannot read raises.
    from tai42_skeleton.config.service import ConfigService
    from tai42_skeleton.operations.reference_graph import settings_references

    settings = await ConfigService.from_app().read_deployment_settings("tool_settings_referee")
    pairs: list[tuple[str, ReferenceHolder]] = []
    for setting, refs in await settings_references(settings):
        for ref in refs:
            if ref.registry != "tool" or ref.name not in names:
                continue
            if ref.site is None:
                raise RuntimeError(f"setting {setting.env_var} names tool {ref.name!r} at no site")
            holder = holder_kinds.SETTING.holder(
                name=setting.env_var,
                locator={"site": ref.site},
                summary=f"setting {setting.env_var!r} names {ref.name!r} at {ref.site}",
            )
            pairs.append((ref.name, holder))
    return _by_name(pairs)


def register_platform_tool_referees() -> None:
    """Arm the platform-internal referees on the live app's rename and delete referee collections.

    A startup/reload handler (the collections are reset each ``start()``, so this re-arms
    every epoch). One rename registration per in-house holder surface; the settings referee
    is registered on the delete seam too.
    """
    for referee in (
        _schedule_referee,
        _hook_referee,
        _conversation_route_referee,
        _tool_extensions_referee,
        _parked_interaction_referee,
        _states_referee,
        _settings_referee,
    ):
        tai42_app.tools.register_rename_referee(referee)
    tai42_app.tools.register_delete_referee(_settings_referee)
