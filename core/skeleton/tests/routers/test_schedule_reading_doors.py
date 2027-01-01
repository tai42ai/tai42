"""Each door whose act reads who uses a thing reads the stored schedules, and starts nothing by it.

Who uses a connector's tools is asked before an account that owns it is removed, before an edit takes one of its
tools away, and to show what a removal would do; those doors are driven over HTTP. Every other reader of the stored
schedules is asked under the door whose act asks it.
"""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock

import httpx
import mcp.types
import pytest
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.routing import Route
from tai42_contract.accounts import MemberAction, OwnedChoice
from tai42_contract.backend import SCHEDULE_KIND, OwnedSchedule
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.ownership import OwnedKind, OwnedRecord
from tai42_contract.states import StateContext
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ReferenceHolder
from tai42_kit.ownership import whole_store_registration
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_INPUT_ARG,
    SCHEDULE_STATE_BINDING_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)

from tai42_skeleton.access_control import policy_version, principal_lifecycle
from tai42_skeleton.app import attach_validators, instance
from tai42_skeleton.app.ownership_facet import OwnershipFacet
from tai42_skeleton.connectors.custom import edit, kept_names, ownership, store
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.conversations.media_meta import InboundMediaMeta, MediaClaim
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.middleware.door_deposit import DoorDepositMiddleware
from tai42_skeleton.operations import member_actions as member_actions_ops
from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.operations.holders import JudgedConfig
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.ownership import principal_end
from tai42_skeleton.states import consumers
from tai42_skeleton.states.context import state_context

from .._fakes.mcp_surface import clean_server
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.team_kinds import TeamKindStore, removal_from
from ..connectors.custom._records import custom_record
from ..tools._binding_save_fixtures import STATE, TEMPLATE, binding

pytestmark = pytest.mark.usefixtures("process_app_bound", "admin_caller", "access_control_off", clean_server.__name__)

_MAKER = "maker"
_RELAY = "relay_0a1b2c3d"
_SCHEDULE_TOOLS = "tests.app._fixtures.schedule_tools"
_SCHEDULING_BACKEND = Manifest.model_validate(
    {
        "tools": [
            {
                "title": "sched",
                "module": _SCHEDULE_TOOLS,
                "include": ["backend_list_schedules", "backend_delete_schedule"],
            }
        ]
    }
)


class _Connector(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = CUSTOM_CONNECTOR_KIND


class _Removal(BaseModel):
    owned: OwnedChoice | None = None


class _Removed(BaseModel):
    """The removal's answer: nothing beside its landing."""


class _Accounts:
    """An accounts provider whose one action removes an account through the platform's admin services."""

    def member_actions(self) -> list[MemberAction]:
        return [
            MemberAction(
                id="remove",
                label=TemplatedText(content="Remove"),
                scope="member_row",
                ends_account="member",
                input_model=_Removal,
                result_model=_Removed,
            )
        ]

    async def invoke_member_action(self, _action_id: str, *, target: str, payload: _Removal) -> _Removed:
        await principal_lifecycle.SkeletonAccountsAdminServices().remove_policy(target, payload.owned)
        return _Removed()


def _routes() -> list[Route]:
    from tai42_skeleton.routers import connectors, member_actions, principals

    return [
        Route("/api/auth/principals/{user_id}", principals.delete_principal, methods=["DELETE"]),
        Route("/api/auth/principals/{user_id}/end", principals.read_principal_end, methods=["GET"]),
        Route("/api/auth/member-actions/invoke", member_actions.invoke_member_action, methods=["POST"]),
        Route("/api/connectors/{connector_id}", connectors.edit_connector, methods=["PUT"]),
    ]


def _own_the_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    """The maker owns the connector ``relay``, which serves ``send``."""
    record = custom_record(
        owner=_MAKER, type="mcp-url", definition={"url": "https://mcp.acme.test/mcp"}, credential={"kind": "none"}
    )
    tools = [mcp.types.Tool(name="send", inputSchema={"type": "object"})]
    kept = KeptListing(title=_RELAY, connector_id=_RELAY, tools=tools, listed_at=datetime(2026, 1, 1, tzinfo=UTC))
    for module in (store, ownership):
        monkeypatch.setattr(module, "read_custom_connector", AsyncMock(return_value=record))
    for module in (kept_names, edit):
        monkeypatch.setattr(module, "read_connector_listings", AsyncMock(return_value=[kept]))
    monkeypatch.setattr(edit, "read_mounted_settings", AsyncMock(return_value=[]))
    monkeypatch.setattr(edit, "require_connector_store", lambda: None)
    monkeypatch.setattr("tai42_skeleton.ownership.owner_write.record_held", lambda _kind, _name: nullcontext())
    config = JudgedConfig(presets=StoredPresets({}), settings_references=(), tool_extensions={})
    for module in (edit, principal_end):
        monkeypatch.setattr(module, "live_judged_config", AsyncMock(return_value=config))

    connectors = TeamKindStore({_RELAY: _Connector(owner=_MAKER)})
    kind = whole_store_registration(
        CUSTOM_CONNECTOR_KIND,
        read_all=connectors.read_all,
        rewrite=connectors.rewrite,
        remove_with_owner=removal_from(connectors.records),
    )
    registered = OwnershipFacet.registration
    monkeypatch.setattr(
        OwnershipFacet,
        "registration",
        lambda facet, key: kind if key == CUSTOM_CONNECTOR_KIND.key else registered(facet, key),
    )
    monkeypatch.setattr(OwnershipFacet, "registrations", lambda _facet: [kind])


class _AccountRows:
    """The accounts' rows as the doors read them and as the principal guard holds and removes them."""

    connection = None

    def __init__(self) -> None:
        self.rows = {name: {"user_id": name, "display_name": name, "kind": "human"} for name in ("admin", _MAKER)}

    async def get_principal(self, user_id: str) -> dict[str, Any] | None:
        return self.rows.get(user_id)

    read = get_principal

    async def refuse_if_last_admin(self, _user_id: str) -> None:
        return None

    async def delete(self, user_id: str) -> tuple[bool, bool]:
        found = self.rows.pop(user_id, None) is not None
        return found, found

    @asynccontextmanager
    async def principal_guard_txn(self) -> AsyncIterator[_AccountRows]:
        yield self


def _hold_the_accounts(monkeypatch: pytest.MonkeyPatch) -> _AccountRows:
    """The administrator's and the maker's accounts; what a removal reads and writes beside them is stood in for."""
    accounts = _AccountRows()
    for module in (principals_ops, principal_lifecycle):
        monkeypatch.setattr(module, "access_control_store", lambda: accounts)
    monkeypatch.setattr(principals_ops, "_login_owning_providers", list)
    monkeypatch.setattr(member_actions_ops, "active_accounts_providers", lambda: [("neutral", _Accounts())])
    monkeypatch.setattr(principal_end, "pending_receipts_on", AsyncMock(return_value=0))
    monkeypatch.setattr(principal_end, "command_session_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(principal_end, "record_principal_end", AsyncMock(return_value=None))
    limits = SimpleNamespace(remove=AsyncMock())
    monkeypatch.setattr(principal_lifecycle, "person_limits_store", lambda: limits)
    monkeypatch.setattr(policy_version, "bump_policy_version", AsyncMock())
    monkeypatch.setattr(principal_lifecycle, "revoke_owned_keys", AsyncMock())
    monkeypatch.setattr(principal_lifecycle, "remove_conversions_of", AsyncMock())
    admin = SimpleNamespace(caller_id="admin", is_admin=True)
    for module in (principals_ops, member_actions_ops):
        monkeypatch.setattr(module, "resolve_caller", AsyncMock(return_value=admin))
    return accounts


@asynccontextmanager
async def _served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[httpx.AsyncClient, _AccountRows]]:
    """The live app over a scheduling backend whose schedule ``nightly`` fires the connector's tool."""
    set_ownership_gate(monkeypatch, enable=False)
    async with instance.app.app_context(_SCHEDULING_BACKEND):
        tools = importlib.import_module(_SCHEDULE_TOOLS)
        nightly = {
            "args": [],
            "kwargs": {
                tools.TOOL_NAME_KEY: "relay__send",
                SCHEDULE_TARGET_KIND_ARG: "tool",
                SCHEDULE_CONTRACT_ARG: {"start_expr": {"id": "jq/start"}},
                SCHEDULE_STATE_BINDING_ARG: binding(templates=[TEMPLATE]).model_dump(mode="json", exclude_none=True),
                SCHEDULE_INPUT_ARG: {"text": "digest", "attachments": ["m1"]},
            },
            "cadence": {"kind": "interval", "every": 60.0, "relative": False},
            "paused": False,
            "ownership": {"owner": "admin", "visibility": "private", "enabled": True, "shared_with": None},
        }
        monkeypatch.setattr(tools, "store", {"nightly": nightly})
        schedules = TeamKindStore({"nightly": OwnedSchedule(owner="admin")})
        instance.app.ownership.register(
            whole_store_registration(SCHEDULE_KIND, read_all=schedules.read_all, rewrite=schedules.rewrite)
        )
        _own_the_connector(monkeypatch)
        accounts = _hold_the_accounts(monkeypatch)
        transport = httpx.ASGITransport(app=DoorDepositMiddleware(Starlette(routes=_routes())))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, accounts


async def test_the_reading_of_an_account_s_end_names_the_schedule_that_uses_what_it_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _served(monkeypatch) as (client, _accounts):
        answer = await client.get(f"/api/auth/principals/{_MAKER}/end")

    assert answer.status_code == 200, answer.text
    [used] = answer.json()["data"]["used_by_others"]
    assert (used["name"], [holder["summary"] for holder in used["holders"]]) == (
        _RELAY,
        ["schedule 'nightly' fires 'relay__send'"],
    )


@pytest.mark.parametrize("door", ["principals", "member actions"])
async def test_an_account_owning_what_a_schedule_uses_is_removed(monkeypatch: pytest.MonkeyPatch, door: str) -> None:
    requests: dict[str, tuple[str, str, dict[str, Any]]] = {
        "principals": ("DELETE", f"/api/auth/principals/{_MAKER}", {"owned": "delete"}),
        "member actions": (
            "POST",
            "/api/auth/member-actions/invoke",
            {
                "action_key": member_actions_ops._encode_action_key("neutral", "remove"),
                "target_handle": member_actions_ops._encode_handle("neutral", _MAKER),
                "input": {"owned": "delete"},
            },
        ),
    }
    method, path, body = requests[door]
    async with _served(monkeypatch) as (client, accounts):
        answer = await client.request(method, path, json=body)

    assert answer.status_code == 200, answer.text
    assert _MAKER not in accounts.rows


@pytest.mark.parametrize("change", [{"exclude_tools": ["send"]}, {"name": "beacon"}])
async def test_an_edit_that_takes_away_a_tool_a_schedule_fires_is_refused_naming_the_schedule(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    async with _served(monkeypatch) as (client, _accounts):
        monkeypatch.setattr(edit, "check_new_name", AsyncMock())
        answer = await client.put(f"/api/connectors/{_RELAY}", json=change)

    assert answer.status_code == 409, answer.text
    assert "schedule 'nightly' fires 'relay__send'" in answer.json()["error"]


async def _tool_users() -> list[str]:
    asked = [await referee(frozenset({"relay__send"})) for referee in instance.app.tools.delete_referees()]
    return _summaries(holder for answer in asked for holder in answer.get("relay__send", []))


async def _stored_file_users() -> list[str]:
    return _summaries((await instance.app._template_delete_referee_registry.held_templates())["jq/start"])


async def _attachment_users() -> list[str]:
    asked = [await referee(STATE.name, TEMPLATE) for referee in instance.app.tools.detach_referees()]
    return _summaries(holder for answer in asked for holder in answer)


async def _state_users() -> list[str]:
    return _summaries((await consumers.schedule_holders(frozenset({STATE.name})))[STATE.name])


async def _stored_bindings() -> list[str]:
    return [holder.label() for holder, _binding in await attach_validators._stored_door_bindings()]


def _summaries(holders: Iterable[ReferenceHolder]) -> list[str]:
    return [holder.summary for holder in holders]


_READS: dict[str, tuple[Callable[[], Awaitable[list[str]]], str]] = {
    "a tool's users": (_tool_users, "schedule 'nightly' fires 'relay__send'"),
    "a stored file's users": (_stored_file_users, "schedule 'nightly' names 'jq/start' at start_expr"),
    "an attachment's users": (_attachment_users, "schedule 'nightly'"),
    "a state's users": (_state_users, f"schedule 'nightly' binds state {STATE.name!r}"),
    "the stored bindings": (_stored_bindings, "schedule 'nightly'"),
}


@pytest.mark.parametrize(
    ("door", "read"),
    [
        ("api:presets", "a tool's users"),
        ("api:manifest", "a tool's users"),
        ("api:config", "a tool's users"),
        ("api:marketplace", "a tool's users"),
        ("api:templates", "a stored file's users"),
        ("api:storage", "a stored file's users"),
        ("api:jq-library", "a stored file's users"),
        ("api:marketplace", "a stored file's users"),
        ("api:states", "a state's users"),
        ("api:states", "an attachment's users"),
        ("api:states", "the stored bindings"),
        ("api:hooks", "the stored bindings"),
        ("api:conversations", "the stored bindings"),
        ("api:backup", "the stored bindings"),
    ],
)
async def test_the_read_a_door_s_act_makes_finds_the_schedule(
    monkeypatch: pytest.MonkeyPatch, door: str, read: str
) -> None:
    ask, told = _READS[read]
    async with _served(monkeypatch):
        with state_context(StateContext(door=door, candidates=None, thread=None)):
            assert await ask() == [told]


@pytest.mark.parametrize("door", ["api:interactions", "continuation", "api:model-call", "api:sessions", "system"])
async def test_an_upload_a_stored_schedule_names_is_settled_to_it_at_its_next_read(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    settled = AsyncMock()
    monkeypatch.setattr(media_claims, "settle_media_claim", settled)
    upload = SimpleNamespace(
        media_id="m1", pending=True, retiring=False, claims=[MediaClaim(kind="schedule", record_id="nightly")]
    )
    async with _served(monkeypatch):
        with state_context(StateContext(door=door, candidates=None, thread=None)):
            assert await media_claims.settle_written_claims(cast("InboundMediaMeta", upload))

    settled.assert_awaited_once_with("m1", kind="schedule", record_id="nightly")
