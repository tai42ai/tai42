"""The conversation-route CRUD operations: create (pass-role bind + target-exists + jq
compile + callback-secret mint), get/list (secret withheld), delete (with thread-index
reclamation + parked-ask cascade), the slug guard, and the registered target bind validator."""

from __future__ import annotations

import time
from typing import Any, cast

import pytest
from tai42_contract.conversations import (
    ApiConversationRoute,
    ApiConversationRouteCreate,
    ConversationRouteCreate,
    ReplyTexts,
)
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.template import TemplatedText
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError, ValidationRejectedError

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.memory_resource_manager import resource_manager_holding
from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.session_target_owner import sessions_owned_by
from .._fakes.stored_file_ownership import HeldStoredFiles, install_stored_file_ownership
from .conftest import DOOR_RULE_REFUSALS, _assert_park_cancelled, _seed_park, create_record


class _FakeRouteRequest:
    """The minimal request surface ``_extract_route_create`` reads: an async JSON body and
    the ``route_name`` path param — enough to drive the real HTTP-door extractor without a
    live server."""

    def __init__(self, body: dict, route_name: str) -> None:
        self._body = body
        self.path_params = {"route_name": route_name}

    async def json(self) -> dict:
        return self._body


async def _seed_thread_on(route_name: str, *, door: str, thread_id: str) -> None:
    """One delivered record on ``route_name``, so the route's thread index holds a thread."""
    now = time.time()
    await create_record(
        ConversationRecordStore(ConversationsSettings()),
        ConversationRecord(
            message_id=f"m-{thread_id}",
            route_name=route_name,
            door=door,  # type: ignore[arg-type]
            thread_id=thread_id,
            client_address="alice/user-1",
            caller_principal="alice" if door == "api:conversations-messages" else None,
            callback_url="https://example.com/cb" if door == "api:conversations-messages" else None,
            our_identity="+15550001111" if door.startswith("channel:") else None,
            origin="client",
            inbound_text="ask",
            answer_status="answered",
            answer="the answer",
            delivery_status=DeliveryStatus.DELIVERED,
            created_at=now,
            updated_at=now,
        ),
    )


async def test_create_api_route_mints_and_shows_the_secret_once(wired):
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True
    assert result["callback_secret"]  # shown once here
    # The stored fingerprint is the one the bind derived, never a client value.
    assert wired.rows["chat"].runs_as_fingerprint == "fp-derived"
    assert wired.rows["chat"].callback_secret == result["callback_secret"]
    # The route view withholds the secret.
    assert "callback_secret" not in result["route"]


async def test_route_create_seam_binds_extractor_to_the_operation(wired):
    """The real HTTP-door binding: ``_extract_route_create`` -> ``op.func(**kwargs)`` exactly
    as ``adapter.py`` dispatches it. This is the seam the un-wired ``turns_per_hour_override``
    param broke: the extractor's ``model_dump()`` always emits the key, so an operation
    signature missing it TypeErrors -> 500 on EVERY route create.

    Once WITHOUT the key in the body (the default path) and once WITH a
    positive override (proving it persists to the stored row)."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.decorator import operation_metadata_of

    # The conversations router registers its routes against the ``tai42_app`` handle at
    # import time (as the runtime does), so bind a built app for
    # that one-shot import; the extractor and the operation themselves need no bound app to
    # run, and the operation still resolves its agents/manager through the ``wired`` fakes.
    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers.conversations import _extract_route_create

    op = operation_metadata_of(ops.create_conversation_route)
    base = {
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "callback_url": "https://example.com/cb",
    }

    # Default path: body omits the override entirely; the extractor still emits the key and
    # the operation accepts it, storing ``None``.
    kwargs = await _extract_route_create(cast(Any, _FakeRouteRequest(dict(base), "chat")))
    result = await op.func(**kwargs)
    assert isinstance(result, dict)
    assert result["created"] is True
    assert wired.rows["chat"].turns_per_hour_override is None

    # Override path: a positive override rides the body through the seam and persists.
    kwargs_over = await _extract_route_create(
        cast(Any, _FakeRouteRequest({**base, "turns_per_hour_override": 6000}, "fast"))
    )
    result_over = await op.func(**kwargs_over)
    assert isinstance(result_over, dict)
    assert result_over["created"] is True
    stored = await wired.get_route("fast")
    assert stored is not None
    assert stored.turns_per_hour_override == 6000


async def test_route_create_seam_persists_reply_texts(wired):
    """The same extractor -> operation -> store seam carries ``reply_texts``: a body that sets
    the catalogue lands it on the stored row, and a body that omits it stores ``None`` (the
    built-in replies apply at turn time)."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.decorator import operation_metadata_of

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers.conversations import _extract_route_create

    op = operation_metadata_of(ops.create_conversation_route)
    base = {
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "callback_url": "https://example.com/cb",
    }

    # Default path: body omits the catalogue; the stored row carries ``None``.
    kwargs = await _extract_route_create(cast(Any, _FakeRouteRequest(dict(base), "chat")))
    result = await op.func(**kwargs)
    assert isinstance(result, dict)
    assert result["created"] is True
    assert wired.rows["chat"].reply_texts is None

    # Custom path: the catalogue rides the body through the seam and persists verbatim.
    texts = {"error": "Lo sentimos, algo salió mal.", "pairing_code": "Tu código: {pairing_code}"}
    kwargs_custom = await _extract_route_create(cast(Any, _FakeRouteRequest({**base, "reply_texts": texts}, "spanish")))
    result_custom = await op.func(**kwargs_custom)
    assert isinstance(result_custom, dict)
    assert result_custom["created"] is True
    stored = await wired.get_route("spanish")
    assert stored is not None
    assert stored.reply_texts == ReplyTexts.model_validate(texts)


async def test_route_create_seam_refuses_a_malformed_reply_catalogue(wired):
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers.conversations import _extract_route_create

    base = {
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "callback_url": "https://example.com/cb",
    }
    with pytest.raises(BadRequestError, match="reply_texts"):
        await _extract_route_create(cast(Any, _FakeRouteRequest({**base, "reply_texts": {"error": "  "}}, "chat")))
    assert wired.rows == {}


async def test_the_operation_stores_and_refuses_reply_texts_on_a_direct_call(wired):
    # The MCP tool and a direct call bypass the HTTP extractor; the operation validates the same catalogue.
    fields: dict[str, Any] = {
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "door": "api:conversations-messages",
    }
    await ops.create_conversation_route(
        route_name="chat", reply_texts=cast(Any, {"slow_down": "Más despacio."}), **fields
    )
    assert wired.rows["chat"].reply_texts == ReplyTexts(slow_down="Más despacio.")
    with pytest.raises(BadRequestError, match="invalid conversation route") as caught:
        await ops.create_conversation_route(
            route_name="other", reply_texts=cast(Any, {"pairing_code": "no code"}), **fields
        )
    assert "reply_texts" in str(caught.value)
    assert "other" not in wired.rows


async def test_the_operation_refuses_a_route_body_with_the_http_door_text(wired):
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers.conversations import _extract_route_create

    sent = "sent-value-7f3a"
    fields: dict[str, Any] = {
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "reply_texts": {"pairing_code": sent},
    }
    with pytest.raises(BadRequestError) as at_http:
        await _extract_route_create(cast(Any, _FakeRouteRequest(fields, "chat")))
    with pytest.raises(BadRequestError) as at_operation:
        await ops.create_conversation_route(route_name="chat", **fields)
    assert str(at_operation.value) == str(at_http.value)
    assert sent not in str(at_operation.value)
    assert wired.rows == {}


async def test_route_create_seam_persists_locale(wired):
    """The same extractor -> operation -> store seam carries the route's default ``locale``: a
    body that sets it lands the canonicalized default on the stored row (and the public view),
    and a body that omits it stores ``None`` (no route default)."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.decorator import operation_metadata_of

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers.conversations import _extract_route_create

    op = operation_metadata_of(ops.create_conversation_route)
    base = {
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "callback_url": "https://example.com/cb",
    }

    # Default path: body omits the locale; the stored row carries ``None``.
    kwargs = await _extract_route_create(cast(Any, _FakeRouteRequest(dict(base), "chat")))
    result = await op.func(**kwargs)
    assert isinstance(result, dict)
    assert result["created"] is True
    assert wired.rows["chat"].locale is None

    # Default path: a locale rides the body through the seam, is canonicalized, and persists.
    kwargs_locale = await _extract_route_create(cast(Any, _FakeRouteRequest({**base, "locale": "he-il"}, "hebrew")))
    result_locale = await op.func(**kwargs_locale)
    assert isinstance(result_locale, dict)
    assert result_locale["created"] is True
    stored = await wired.get_route("hebrew")
    assert stored is not None
    assert stored.locale == "he-IL"
    assert result_locale["route"]["locale"] == "he-IL"


async def test_create_defaults_initial_mode_to_agent_and_surfaces_it(wired):
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    # The default surfaces in the stored row and the public view.
    assert wired.rows["chat"].initial_mode == "agent"
    assert result["route"]["initial_mode"] == "agent"


async def test_create_stores_a_manual_initial_mode(wired):
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
        initial_mode="manual",
    )
    assert wired.rows["chat"].initial_mode == "manual"
    assert result["route"]["initial_mode"] == "manual"

    got = await ops.get_conversation_route("chat")
    assert got["initial_mode"] == "manual"


async def test_create_manual_on_an_agent_template_target_is_allowed(wired):
    # Manual is valid for EVERY target: the create never refuses on the target.
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="mute",
        runs_as="svc",
        callback_url="https://example.com/cb",
        initial_mode="manual",
    )
    assert result["created"] is True
    assert wired.rows["chat"].initial_mode == "manual"


async def test_create_manual_on_a_tool_target_is_allowed(wired):
    # A tool target holds no thread memory to append, so manual mode is always allowed for it.
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
        initial_mode="manual",
    )
    assert result["created"] is True
    assert wired.rows["chat"].initial_mode == "manual"


async def test_create_channel_route_carries_no_secret(wired):
    result = await ops.create_conversation_route(
        route_name="line",
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="+15550001111",
    )
    assert result["callback_secret"] is None
    assert wired.rows["line"].callback_secret is None


async def test_create_poll_only_api_route_carries_no_secret(wired):
    # A poll-only api route (no callback declared) signs nothing: it mints no secret and
    # reads its answers back from the poll door.
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
    )
    assert result["created"] is True
    assert result["callback_secret"] is None
    assert wired.rows["chat"].callback_secret is None
    assert wired.rows["chat"].callback_url is None


async def test_create_is_an_upsert(wired):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc2",
        callback_url="https://example.com/cb2",
    )
    assert result["created"] is False
    assert wired.rows["chat"].runs_as == "svc2"


async def test_a_channel_identity_is_stored_canonicalized(wired):
    # Inbound routing matches by equality on the canonical form, so the row is stored
    # canonicalized — a verbatim row would match nothing and hide duplicates.
    await ops.create_conversation_route(
        route_name="line",
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="  +15550001111  ",
    )
    assert wired.rows["line"].our_identity == "+15550001111"


async def test_a_second_route_claiming_one_channel_identity_is_refused(wired):
    await ops.create_conversation_route(
        route_name="line-a",
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="+15550001111 ",
    )
    # The same number under a different spelling is one identity, so the second route is
    # refused here rather than leaving the routing table unresolvable.
    with pytest.raises(BadRequestError, match="already routed by 'line-a'"):
        await ops.create_conversation_route(
            route_name="line-b",
            door="channel:twilio",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            our_identity="+15550001111",
        )
    assert "line-b" not in wired.rows


async def test_a_route_may_re_claim_its_own_channel_identity(wired):
    # The create door is an UPSERT: editing a row must not trip over the identity that row
    # itself already holds.
    for runs_as in ("svc", "svc2"):
        await ops.create_conversation_route(
            route_name="line",
            door="channel:twilio",
            target_kind="agent",
            target_name="relay",
            runs_as=runs_as,
            our_identity="+15550001111",
        )
    assert wired.rows["line"].runs_as == "svc2"


async def test_the_same_identity_on_another_channel_is_a_different_route(wired):
    # The pair is (channel, identity): the same handle on a different medium is a
    # different destination, and both rows resolve.
    for route_name, channel in (("line", "twilio"), ("tg", "telegram")):
        await ops.create_conversation_route(
            route_name=route_name,
            door=f"channel:{channel}",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            our_identity="+15550001111",
        )
    assert set(wired.rows) == {"line", "tg"}


async def test_create_rejects_a_colon_channel_name(wired):
    # The channel name qualifies the dedupe and outbound-index keys ahead of the provider's
    # own id, so a ``:`` in it would move that boundary.
    with pytest.raises(BadRequestError, match=r"(?s)invalid conversation route: .*door is neither"):
        await ops.create_conversation_route(
            route_name="line",
            door="channel:twi:lio",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            our_identity="+15550001111",
        )
    assert wired.rows == {}


async def test_create_rejects_unknown_agent(wired):
    with pytest.raises(BadRequestError, match=r"^route target agent 'ghost' is not a registered agent$"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="agent",
            target_name="ghost",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )


async def test_create_refuses_a_channel_no_plugin_registered(wired):
    with pytest.raises(BadRequestError, match=r"^route channel 'ghost' is not a registered channel$"):
        await ops.create_conversation_route(
            route_name="line",
            door="channel:ghost",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            our_identity="+15550001111",
        )
    assert wired.rows == {}


def test_the_http_door_answers_a_400_naming_an_unregistered_channel(wired):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers import conversations as router

    routes = [Route("/api/conversations/{route_name}", router.create_conversation_route, methods=["POST"])]
    response = TestClient(Starlette(routes=routes)).post(
        "/api/conversations/line",
        json={
            "door": "channel:ghost",
            "target_kind": "agent",
            "target_name": "relay",
            "runs_as": "svc",
            "our_identity": "+15550001111",
        },
    )
    assert response.status_code == 400
    assert "route channel 'ghost' is not a registered channel" in response.text
    assert wired.rows == {}


async def test_an_unknown_target_and_an_unknown_channel_are_one_refusal_target_first(wired):
    with pytest.raises(BadRequestError) as caught:
        await ops.create_conversation_route(
            route_name="line",
            door="channel:ghost",
            target_kind="agent",
            target_name="ghost-agent",
            runs_as="svc",
            our_identity="+15550001111",
        )
    assert str(caught.value) == (
        "route target agent 'ghost-agent' is not a registered agent\nroute channel 'ghost' is not a registered channel"
    )
    assert wired.rows == {}


async def test_an_api_route_never_reads_the_channel_registry(wired, monkeypatch):
    from tai42_skeleton.app import instance

    def _unread() -> list[str]:
        raise AssertionError("an api route must not read the channel registry")

    monkeypatch.setattr(instance.app.channels, "names", _unread)
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
    )
    assert result["created"] is True


async def test_create_tool_route_validates_tool_and_compiles_exprs(wired):
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        start_expr=TemplatedText(content="{message: .message, who: .sender}"),
        reply_expr=TemplatedText(content=".reply // null"),
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True
    row = wired.rows["chat"]
    assert row.target_kind == "tool"
    assert row.target_name == "echo-tool"
    assert row.start_expr == TemplatedText(content="{message: .message, who: .sender}")
    assert row.reply_expr == TemplatedText(content=".reply // null")


async def test_create_tool_route_renders_and_stores_by_id_exprs(wired):
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        start_expr=TemplatedText(id="route-payload"),
        reply_expr=TemplatedText(id="route-reply"),
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True
    row = wired.rows["chat"]
    # The stored shape holds the templated text by id; the create rendered it (through the
    # bound resource manager) only to compile-check the jq it resolves to.
    assert row.start_expr == TemplatedText(id="route-payload")
    assert row.reply_expr == TemplatedText(id="route-reply")


@pytest.mark.parametrize("field", ["start_expr", "cancel_expr", "resume_expr", "extras_expr", "reply_expr"])
async def test_create_refuses_an_id_the_store_lacks(wired, field: str):
    exprs: dict[str, Any] = {field: TemplatedText(id="jq/reply")}
    with pytest.raises(BadRequestError) as caught:
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            runs_as="svc",
            callback_url="https://example.com/cb",
            **exprs,
        )
    assert (
        caught.value.message == f"invalid conversation route: stored id 'jq/reply' at {field} is not a stored template"
    )
    assert wired.rows == {}


async def test_create_rejects_unknown_tool(wired):
    with pytest.raises(BadRequestError, match=r"^route target tool 'ghost-tool' is not a registered tool$"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="ghost-tool",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )


async def test_create_rejects_invalid_start_expr(wired):
    with pytest.raises(BadRequestError, match="start_expr is refused"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            start_expr=TemplatedText(content="{unterminated"),
            runs_as="svc",
            callback_url="https://example.com/cb",
        )


async def test_create_rejects_invalid_reply_expr(wired):
    with pytest.raises(BadRequestError, match="reply_expr is refused"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            reply_expr=TemplatedText(content=".["),
            runs_as="svc",
            callback_url="https://example.com/cb",
        )


async def test_create_compiles_the_door_exprs_with_their_declared_variables(wired):
    # The four door jqs read ``$parked`` and ``reply_expr`` additionally reads ``$turn`` and
    # ``$asks``; each is declared at create-time compilation, so a create referencing them succeeds.
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        start_expr=TemplatedText(content="{ids: [$parked[].id]}"),
        cancel_expr=TemplatedText(content='[$parked[] | select(.status == "asking") | .id]'),
        resume_expr=TemplatedText(content="null"),
        extras_expr=TemplatedText(content="{n: ($parked | length)}"),
        reply_expr=TemplatedText(content="{t: $turn.id, a: ($asks | length), p: ($parked | length)}"),
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True


async def test_create_rejects_a_reply_expr_reading_an_undeclared_variable(wired):
    # ``$asks`` is a reply_expr variable, not a start_expr one: a start_expr referencing it is an
    # undeclared reference and fails to compile, proving the declarations are scoped per field.
    with pytest.raises(BadRequestError, match="start_expr is refused"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            start_expr=TemplatedText(content="{a: $asks}"),
            runs_as="svc",
            callback_url="https://example.com/cb",
        )


async def test_create_refuses_a_tool_target_only_expr_on_an_agent_target(wired):
    with pytest.raises(
        BadRequestError,
        match=r"^invalid conversation route: (?s:.*)conversation route chat targets an agent; "
        r"resume_expr and extras_expr can only shape a tool target's turn",
    ):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="agent",
            target_name="relay",
            start_expr=TemplatedText(content="{text: .message}"),
            resume_expr=TemplatedText(content="null"),
            extras_expr=TemplatedText(content="{}"),
            reply_expr=TemplatedText(content=".text"),
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert "chat" not in wired.rows


async def test_create_stores_a_start_and_a_reply_expr_on_an_agent_target(wired):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        start_expr=TemplatedText(content="{text: .message}"),
        reply_expr=TemplatedText(content=".text"),
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert wired.rows["chat"].start_expr == TemplatedText(content="{text: .message}")
    assert wired.rows["chat"].reply_expr == TemplatedText(content=".text")


async def test_create_refuses_a_tool_target_only_expr_on_a_session_target(wired, monkeypatch):
    sessions_owned_by(monkeypatch, DEPLOYMENT_PRINCIPAL)
    with pytest.raises(
        BadRequestError,
        match=r"conversation route chat targets a session; cancel_expr can only shape a tool target's turn",
    ):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="session",
            target_name="s-1",
            cancel_expr=TemplatedText(content="null"),
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert "chat" not in wired.rows


async def test_create_rejects_a_colon_route_name(wired):
    with pytest.raises(BadRequestError, match=r"^invalid conversation route: route_name: String should match pattern"):
        await ops.create_conversation_route(
            route_name="bad:name",
            door="api:conversations-messages",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )


async def test_create_bind_refusal_leaves_no_row(wired, monkeypatch):
    async def _refuse(caller, kind, runs_as, *, owner=None):
        raise BadRequestError("not yours")

    monkeypatch.setattr(ops, "assert_runs_as_bindable", _refuse)
    with pytest.raises(BadRequestError, match="not yours"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert "chat" not in wired.rows


async def test_create_binding_an_account_is_a_400_and_leaves_no_row(wired, monkeypatch):
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.access_control import management
    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.operations import _authority as authority

    account = AccessPolicy(scopes=["conversations"])

    class _Enforcer:
        def __init__(self, _settings: AccessControlSettings) -> None:
            pass

        async def current_policy_version(self) -> int:
            return 0

        async def get_policy_at(self, user_id: str, version: int) -> AccessPolicy:
            return account if user_id == "alice" else AccessPolicy(scopes=[])

    async def _get_principal(user_id: str) -> dict | None:
        return {"user_id": user_id, "kind": "human"} if user_id == "alice" else None

    async def _caller() -> authority.Caller:
        return authority.Caller(caller_id="alice", policy=account, is_admin=False, owner_claim=None)

    set_access_control(monkeypatch, enable=True)
    every_owner_live(monkeypatch)
    monkeypatch.setattr(authority, "policy_enforcer", _Enforcer)
    monkeypatch.setattr(management, "get_principal", _get_principal)
    monkeypatch.setattr(ops, "assert_runs_as_bindable", authority.assert_runs_as_bindable)
    monkeypatch.setattr(ops, "resolve_caller", _caller)

    with bound_caller_identity("alice"), pytest.raises(BadRequestError) as refused:
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="agent",
            target_name="relay",
            runs_as="alice",
            callback_url="https://example.com/cb",
        )
    assert refused.value.message == (
        "runs_as key 'alice' is an account, not an api key; a route, hook, trigger link or schedule runs as an "
        "api key, so set runs_as to an api key instead"
    )
    assert "chat" not in wired.rows


async def test_get_withholds_the_secret_and_404s_unknown(wired):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    view = await ops.get_conversation_route("chat")
    assert "callback_secret" not in view
    assert view["route_name"] == "chat"
    with pytest.raises(RecordOutOfReachError, match=r"^route missing is not yours or does not exist$"):
        await ops.get_conversation_route("missing")


async def test_get_rejects_a_colon_route_name(wired):
    with pytest.raises(BadRequestError, match="slug"):
        await ops.get_conversation_route("bad:name")


async def test_list_withholds_secrets(wired):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    listed = await ops.list_conversation_routes()
    assert listed["total"] == 1
    assert listed["unreadable"] == 0
    assert all("callback_secret" not in item for item in listed["items"])


async def test_list_counts_an_indexed_route_with_no_row(monkeypatch):
    # A door-level check: a route name indexed with no row is skipped and COUNTED on the
    # envelope's ``unreadable``, never a silently shorter listing.
    from tai42_contract.conversations import ConversationRoute

    from tai42_skeleton.conversations.managers import redis_conversations_manager as redis_module
    from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager

    from .conftest import FakeRedis

    set_ownership_gate(monkeypatch, enable=False)
    fake = FakeRedis()
    monkeypatch.setattr(redis_module, "client_ctx", client_ctx_yielding(fake))
    manager = RedisConversationsManager(ConversationsSettings())
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: manager)

    def _route(name: str) -> ConversationRoute:
        return ApiConversationRoute(
            owner="svc",
            route_name=name,
            door="api:conversations-messages",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            callback_url="https://example.com/cb",
            runs_as_fingerprint="fp-1",
            callback_secret="sec-1",
        )

    await manager.put_route(_route("live"))
    await manager.put_route(_route("orphan"))
    # Drop only the row key, leaving the name in the index behind.
    del fake._strings[ConversationsSettings().keyspace.route_key("orphan")]

    listed = await ops.list_conversation_routes()
    assert listed["total"] == 1
    assert listed["unreadable"] == 1


async def test_delete_removes_then_404s(wired):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert (await ops.delete_conversation_route("chat"))["removed"] is True
    with pytest.raises(NotFoundError):
        await ops.delete_conversation_route("chat")


async def test_delete_reclaims_the_routes_thread_indexes(wired, record_redis):
    # Neither thread index carries a TTL and the prune pass only walks LIVE routes, so a
    # delete that left them behind stranded them in redis forever.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    settings = ConversationsSettings()
    now = time.time()
    for index in range(2):
        await create_record(
            ConversationRecordStore(settings),
            ConversationRecord(
                message_id=f"m{index}",
                route_name="chat",
                door="api:conversations-messages",
                thread_id=f"bridge:chat:alice/user-{index}",
                client_address=f"alice/user-{index}",
                caller_principal="alice",
                callback_url="https://example.com/cb",
                origin="client",
                inbound_text="ask",
                answer_status="answered",
                answer="the answer",
                delivery_status=DeliveryStatus.DELIVERED,
                created_at=now,
                updated_at=now,
            ),
        )
    assert settings.keyspace.route_threads_key("chat") in record_redis._zsets

    assert (await ops.delete_conversation_route("chat"))["removed"] is True

    assert settings.keyspace.route_threads_key("chat") not in record_redis._zsets
    for index in range(2):
        assert settings.keyspace.thread_index_key("chat", f"bridge:chat:alice/user-{index}") not in record_redis._zsets


async def test_an_interrupted_delete_is_finished_by_a_retry_instead_of_404ing(wired, record_redis, monkeypatch):
    # The reclamation runs AFTER the routing row is gone, so a socket timeout, a SIGTERM or
    # a redis blip mid-loop strands whatever it had not reached: nothing walks a name that
    # no longer routes. A retry that answered 404 would leave those keys unnameable forever.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await _seed_thread_on("chat", door="api:conversations-messages", thread_id="bridge:chat:alice/user-1")
    settings = ConversationsSettings()
    inner = record_redis.zrem
    blown = False

    async def _blows_up_once(key, *members):
        nonlocal blown
        if not blown:
            blown = True
            raise TimeoutError("redis socket timeout")
        return await inner(key, *members)

    monkeypatch.setattr(record_redis, "zrem", _blows_up_once)

    with pytest.raises(TimeoutError):
        await ops.delete_conversation_route("chat")

    # The routing row is already gone, so no message can open a thread on the name...
    assert "chat" not in wired.rows
    # ...and the route's thread index survives, holding the work the run never reached.
    assert settings.keyspace.route_threads_key("chat") in record_redis._zsets

    result = await ops.delete_conversation_route("chat")

    # Not a 404: the retry re-ran the reclamation and says the row was not this call's to
    # remove.
    assert result == {"removed": False, "route_name": "chat"}
    assert settings.keyspace.route_threads_key("chat") not in record_redis._zsets
    assert settings.keyspace.thread_index_key("chat", "bridge:chat:alice/user-1") not in record_redis._zsets


async def test_flipping_the_door_of_a_route_that_holds_threads_is_refused(wired, record_redis):
    # The doors key their threads differently, so an api→channel flip cannot re-key the
    # threads the route already holds; it is refused rather than half-applied.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await _seed_thread_on("chat", door="api:conversations-messages", thread_id="bridge:chat:alice/user-1")

    with pytest.raises(BadRequestError, match="holds 1 thread"):
        await ops.create_conversation_route(
            route_name="chat",
            door="channel:twilio",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            our_identity="+15550001111",
        )
    # Refused BEFORE any write: the row still routes exactly as it did.
    assert wired.rows["chat"].door == "api:conversations-messages"


async def test_a_thread_opened_during_the_edit_still_refuses_the_door_flip(wired, record_redis, monkeypatch):
    # A count read a few awaits before the write is no guard at all: the edit resolves its
    # target, compiles its exprs and binds its runs_as key in between, and a first message
    # landing in that window opens the very thread the refusal exists to protect — after
    # which the flip lands anyway, and the revert is refused too.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )

    async def _bind_while_a_first_message_lands(caller, kind, runs_as, *, owner=None):
        await _seed_thread_on("chat", door="api:conversations-messages", thread_id="bridge:chat:alice/user-1")
        return "fp-derived"

    monkeypatch.setattr(ops, "assert_runs_as_bindable", _bind_while_a_first_message_lands)

    with pytest.raises(BadRequestError, match="holds 1 thread"):
        await ops.create_conversation_route(
            route_name="chat",
            door="channel:twilio",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            our_identity="+15550001111",
        )
    assert wired.rows["chat"].door == "api:conversations-messages"


async def test_the_door_of_a_route_holding_no_thread_is_still_editable(wired, record_redis):
    # The refusal is about orphaning threads, not about the door being immutable.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    result = await ops.create_conversation_route(
        route_name="chat",
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="+15550001111",
    )
    assert result["created"] is False
    assert wired.rows["chat"].door.startswith("channel:")


async def test_an_edit_that_keeps_the_door_is_untouched_by_the_guard(wired, record_redis):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await _seed_thread_on("chat", door="api:conversations-messages", thread_id="bridge:chat:alice/user-1")

    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc2",
        callback_url="https://example.com/cb2",
    )
    assert result["created"] is False
    assert wired.rows["chat"].runs_as == "svc2"


async def test_a_channel_change_on_a_route_holding_threads_is_written(wired, record_redis):
    # A channel change keeps the door kind, so the route's threads stay keyed as they are.
    await ops.create_conversation_route(
        route_name="line",
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="+15550001111",
    )
    await _seed_thread_on("line", door="channel:twilio", thread_id="bridge:line:+15550002001")

    result = await ops.create_conversation_route(
        route_name="line",
        door="channel:telegram",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="+15550001111",
    )
    assert result["created"] is False
    assert wired.rows["line"].door == "channel:telegram"


async def test_unclaimed_channel_identity_rejects_a_blank_identity(wired):
    # The identity guard canonicalizes before comparing; a value blank once trimmed keys no
    # route, so the write refuses it rather than storing it unresolvable.
    from tai42_skeleton.conversations import route_writes

    with pytest.raises(route_writes.RouteWriteRefusedError, match="invalid our_identity"):
        await route_writes._unclaimed_channel_identity(wired, route_name="line", channel="twilio", our_identity="   ")


async def test_operations_501_without_a_backend(monkeypatch):
    from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager

    monkeypatch.setattr(ops, "get_conversations_manager", lambda: InMemoryConversationsManager(ConversationsSettings()))
    with pytest.raises(NotSupportedError):
        await ops.list_conversation_routes()
    with pytest.raises(NotSupportedError):
        await ops.list_conversation_threads("chat")
    with pytest.raises(NotSupportedError):
        await ops.get_conversation_thread("chat", "bridge:chat:+15550001111")
    with pytest.raises(NotSupportedError):
        await ops.delete_conversation_thread("chat", "bridge:chat:+15550001111")


async def test_the_route_kind_holds_no_record_without_a_backend(monkeypatch):
    # A principal's end walks every registered kind; a deployment with no routing table holds
    # no route, so the walk reads none instead of failing for a backend the end does not need.
    from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager

    monkeypatch.setattr(ops, "get_conversations_manager", lambda: InMemoryConversationsManager(ConversationsSettings()))
    registration = ops.route_registration()
    assert await registration.list_by_owner("alice") == []
    assert await registration.records_named(["chat"]) == []
    with pytest.raises(RecordOutOfReachError):
        await registration.write_enabled("chat", False)


async def test_delete_route_cascade_cancels_every_thread_park(wired, record_redis, interactions_parks):
    store, fake = interactions_parks
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    thread_a = "bridge:chat:alice/user-0"
    thread_b = "bridge:chat:alice/user-1"
    await _seed_thread_on("chat", door="api:conversations-messages", thread_id=thread_a)
    await _seed_thread_on("chat", door="api:conversations-messages", thread_id=thread_b)
    await _seed_park(store, fake, interaction_id="ia", group_id="ga", thread_id=thread_a)
    await _seed_park(store, fake, interaction_id="ib", group_id="gb", thread_id=thread_b)

    assert (await ops.delete_conversation_route("chat"))["removed"] is True

    # Every thread the route owned had its park cancelled.
    await _assert_park_cancelled(store, fake, interaction_id="ia", thread_id=thread_a)
    await _assert_park_cancelled(store, fake, interaction_id="ib", thread_id=thread_b)


async def test_delete_route_cancels_parks_before_removing_the_routing_row(
    wired, record_redis, interactions_parks, monkeypatch
):
    # A park's whole-run kill delivers the run's FAILED, which resolves the park's thread back to
    # its route+address — reachable only while the routing row stands. So the delete cancels every
    # thread park BEFORE it removes the row; removing the row first would leave that delivery unable
    # to resolve the now-gone route and fail the delete.
    manager = wired
    store, fake = interactions_parks
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    thread = "bridge:chat:alice/user-0"
    await _seed_thread_on("chat", door="api:conversations-messages", thread_id=thread)
    await _seed_park(store, fake, interaction_id="ia", group_id="ga", thread_id=thread)

    from tai42_skeleton.interactions import helper as interactions_helper

    order: list[str] = []
    real_cancel = interactions_helper.cancel_parks_for_thread
    real_delete = manager.delete_route

    async def _cancel(thread_id: str, *, also_subjects=(), reason: str):
        order.append("cancel")
        return await real_cancel(thread_id, also_subjects=also_subjects, reason=reason)

    async def _delete(route_name: str):
        order.append("delete_route")
        return await real_delete(route_name)

    monkeypatch.setattr(interactions_helper, "cancel_parks_for_thread", _cancel)
    monkeypatch.setattr(manager, "delete_route", _delete)

    assert (await ops.delete_conversation_route("chat"))["removed"] is True

    # The park cancel ran before the routing row was removed, and the park is gone.
    assert order == ["cancel", "delete_route"]
    await _assert_park_cancelled(store, fake, interaction_id="ia", thread_id=thread)


# -- the owner-keyed target bind validator + the platform asking-agent rule ----


async def test_create_consults_the_owner_validator_and_refuses_on_messages(wired):
    """The validator registered for the target's owner refuses the create with its message lines (a
    422), and no row is written — a defect the target carries is caught at bind, not run time."""
    from tai42_skeleton.app import instance

    async def _validator(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return [f"target {create.target_name} reads a state nothing binds"]

    instance.app.conversations.register_target_validator("tool", "echo-tool", _validator)

    with pytest.raises(ValidationRejectedError, match="reads a state nothing binds"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert "chat" not in wired.rows


async def test_create_passes_when_the_owner_validator_returns_no_messages(wired):
    from tai42_skeleton.app import instance

    async def _validator(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return []

    instance.app.conversations.register_target_validator("tool", "echo-tool", _validator)

    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True


async def test_a_validator_for_tool_a_does_not_run_for_tool_b(wired):
    """The registry is keyed by owner: a validator registered for one tool never runs for another."""
    from tai42_skeleton.app import instance

    async def _validator(create: ConversationRouteCreate, candidate: object) -> list[str]:
        raise AssertionError("the validator for other-tool must not run for echo-tool")

    instance.app.conversations.register_target_validator("tool", "other-tool", _validator)

    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True


async def test_a_preset_over_a_tool_inherits_its_base_tools_validator(wired):
    """A preset resolves to its base tool (its ``parent_tool`` chain), so the validator registered for
    the base runs for the preset — a second name does not bind around the owner's check."""
    from tai42_skeleton.app import instance

    seen: dict[str, object] = {}

    async def _validator(create: ConversationRouteCreate, candidate: object) -> list[str]:
        seen["name"] = create.target_name
        return [f"owner validator ran for {create.target_name}"]

    instance.app.conversations.register_target_validator("tool", "echo-tool", _validator)

    with pytest.raises(ValidationRejectedError, match="owner validator ran for echo-preset"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-preset",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert seen["name"] == "echo-preset"
    assert "chat" not in wired.rows


async def test_two_plugins_on_two_tools_both_load(wired):
    """Each owner holds its own slot: registering a validator for each of two tools is accepted."""
    from tai42_skeleton.app import instance

    async def _one(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return []

    async def _two(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return []

    instance.app.conversations.register_target_validator("tool", "echo-tool", _one)
    instance.app.conversations.register_target_validator("tool", "other-tool", _two)
    assert instance.app._target_validator_registry.get("tool", "echo-tool") is _one
    assert instance.app._target_validator_registry.get("tool", "other-tool") is _two


async def test_registering_the_same_owner_twice_raises(wired):
    from tai42_skeleton.app import instance

    async def _one(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return []

    async def _two(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return []

    instance.app.conversations.register_target_validator("tool", "echo-tool", _one)
    with pytest.raises(ValueError, match="already registered"):
        instance.app.conversations.register_target_validator("tool", "echo-tool", _two)


async def test_owner_validator_receives_the_full_route_model_and_candidate(wired):
    """The owner validator is handed the whole ``ConversationRouteCreate`` and the target's candidate
    body — not just the name — so it can judge the target against the route's own door fields."""
    from tai42_skeleton.app import instance

    seen: dict[str, object] = {}

    async def _validator(create: ConversationRouteCreate, candidate: object) -> list[str]:
        seen["model"] = create
        seen["candidate"] = candidate
        return [f"reading start_expr {create.start_expr!r} on route {create.route_name!r}"]

    instance.app.conversations.register_target_validator("tool", "echo-tool", _validator)

    with pytest.raises(ValidationRejectedError, match="reading start_expr"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            runs_as="svc",
            callback_url="https://example.com/cb",
            start_expr=TemplatedText(content="{message: .message}"),
        )
    model = seen["model"]
    assert isinstance(model, ApiConversationRouteCreate)
    assert model.route_name == "chat"
    assert model.target_name == "echo-tool"
    assert model.start_expr is not None
    assert model.start_expr.content == "{message: .message}"
    # echo-tool is a base tool, not a preset, so its candidate body is None.
    assert seen["candidate"] is None
    assert "chat" not in wired.rows


async def test_platform_rule_refuses_an_asking_agent_with_no_reply_resume(wired):
    """The platform's own asking-agent rule runs with NO registration (it is plain bind-check code,
    not a registry entry): an agent whose tool_names include ``ask`` bound with neither ``reply_expr``
    nor ``resume_expr`` is refused, and no row is written."""
    with pytest.raises(ValidationRejectedError, match="no reply_expr and no resume_expr"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="asker",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert "chat" not in wired.rows


async def test_platform_rule_refuses_when_only_one_expr_is_present(wired):
    """The asking agent needs BOTH exprs: a route giving only ``reply_expr`` is still refused, the
    message naming the one still missing."""
    with pytest.raises(ValidationRejectedError, match="no resume_expr"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="asker",
            runs_as="svc",
            callback_url="https://example.com/cb",
            reply_expr=TemplatedText(content=".result"),
        )
    assert "chat" not in wired.rows


async def test_platform_rule_passes_an_asking_agent_with_reply_and_resume(wired):
    """The asking agent binds cleanly once the route carries both ``reply_expr`` and ``resume_expr``."""
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="asker",
        runs_as="svc",
        callback_url="https://example.com/cb",
        reply_expr=TemplatedText(content=".result"),
        resume_expr=TemplatedText(content="$parked[0].id"),
    )
    assert result["created"] is True


async def test_platform_rule_ignores_a_non_asking_agent(wired):
    """The platform rule only fires for an agent that can ask: a plain agent (no ``ask`` in its
    tool_names) binds with no exprs at all."""
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True


async def test_platform_rule_fires_for_an_asking_agent_reached_as_a_tool(wired):
    """An agent reached through the ``tool`` kind (its run tool) resolves to the agent, so the
    asking-agent rule fires there too — a second name is not a way around the check."""
    with pytest.raises(ValidationRejectedError, match="no reply_expr and no resume_expr"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="asker",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert "chat" not in wired.rows


async def test_platform_rule_reads_baked_tool_names_for_a_preset_over_an_agent(wired):
    """A preset over an agent binds only as ``tool`` and BAKES the agent's tool_names; the asking-agent
    rule reads the baked list from the candidate body. A preset baking ``ask`` with no reply/resume is
    refused; one baking an empty list overrides the agent to not-asking and binds."""
    from tai42_contract.presets import PresetBody

    from tai42_skeleton.conversations.target_validators import target_bind_refusal_lines

    route = ApiConversationRouteCreate(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="asker-preset",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )

    asking = PresetBody(base_tool="asker", description="d", fixed_kwargs={"tool_names": ["ask"]})
    lines = await target_bind_refusal_lines(route, asking)
    assert any("no reply_expr and no resume_expr" in line for line in lines)

    quiet = PresetBody(base_tool="asker", description="d", fixed_kwargs={"tool_names": []})
    assert await target_bind_refusal_lines(route, quiet) == []


async def test_platform_rule_names_the_agent_and_the_preset_that_runs_it(wired):
    """The asking-agent line names the agent whose run tool a route targets, and names both the preset and
    the agent it runs when the route targets a preset over the agent."""
    from tai42_contract.conversation_target import ConversationTargetKind
    from tai42_contract.presets import PresetBody

    from tai42_skeleton.conversations.target_validators import target_bind_refusal_lines

    def _route(target_kind: ConversationTargetKind, target_name: str) -> ApiConversationRouteCreate:
        return ApiConversationRouteCreate(
            route_name="chat",
            door="api:conversations-messages",
            target_kind=target_kind,
            target_name=target_name,
            runs_as="svc",
            callback_url="https://example.com/cb",
        )

    assert await target_bind_refusal_lines(_route("tool", "asker"), None) == [
        "agent 'asker' can ask its caller (its tool_names include 'ask') but the route declares no "
        "reply_expr and no resume_expr: a caller-ask has no reply/resume path"
    ]
    asking = PresetBody(base_tool="asker", description="d", fixed_kwargs={"tool_names": ["ask"]})
    assert await target_bind_refusal_lines(_route("tool", "asker-preset"), asking) == [
        "preset 'asker-preset' runs agent 'asker', which can ask its caller (its tool_names include 'ask') "
        "but the route declares no reply_expr and no resume_expr: a caller-ask has no reply/resume path"
    ]


# -- A preset write re-checks the routes still bound to the preset ----


async def test_bound_route_recheck_refuses_a_save_that_would_break_it(wired, monkeypatch):
    """A save whose new version would leave a bound route unable to bind is refused, naming the route.
    The candidate (the unsaved new version) is what the owner's validator judges."""
    from tai42_contract.presets import PresetBody

    import tai42_skeleton.conversations as conv_pkg
    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.errors import ConflictError
    from tai42_skeleton.operations.presets.bound_route_gate import SaveWrite, assert_bound_routes_still_bind

    async def _validator(create: ConversationRouteCreate, candidate: PresetBody | None) -> list[str]:
        if candidate is not None and candidate.fixed_kwargs.get("broken"):
            return [f"target {create.target_name} reads a state nothing binds"]
        return []

    instance.app.conversations.register_target_validator("tool", "echo-tool", _validator)
    # A route bound to a preset over echo-tool (its target resolves to the echo-tool owner).
    await ops.create_conversation_route(
        route_name="r1",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-preset",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    # The write-chain helper reads routes through the conversations module's manager.
    monkeypatch.setattr(conv_pkg, "get_conversations_manager", lambda: wired)

    good = PresetBody(base_tool="echo-tool", description="d", fixed_kwargs={})
    await assert_bound_routes_still_bind("echo-preset", good, SaveWrite())  # the new version still binds → no refusal

    bad = PresetBody(base_tool="echo-tool", description="d", fixed_kwargs={"broken": True})
    with pytest.raises(ConflictError) as refused:
        await assert_bound_routes_still_bind("echo-preset", bad, SaveWrite())
    assert str(refused.value) == (
        "preset 'echo-preset' cannot be saved — the new version would leave conversation route(s) unable to "
        "bind: route 'r1', bound to preset 'echo-preset': the new version cannot bind it "
        "(target echo-preset reads a state nothing binds)"
    )


async def test_bound_route_recheck_ignores_a_preset_no_route_binds(wired, monkeypatch):
    """A save of a preset no route targets is never refused by the re-check."""
    import tai42_skeleton.conversations as conv_pkg
    from tai42_skeleton.operations.presets.bound_route_gate import SaveWrite, assert_bound_routes_still_bind

    monkeypatch.setattr(conv_pkg, "get_conversations_manager", lambda: wired)
    # No routes exist at all — the re-check finds nothing to refuse.
    await assert_bound_routes_still_bind("echo-preset", None, SaveWrite())


async def test_a_route_bound_to_the_preset_is_a_delete_holder(wired, monkeypatch):
    """A route bound to the preset is a ``conversation route`` holder of its delete, through the armed route referee."""
    import tai42_skeleton.conversations as conv_pkg
    from tai42_skeleton.app import instance, tool_referees
    from tai42_skeleton.operations.holders import JudgedConfig, delete_holders
    from tai42_skeleton.operations.reference_graph import StoredPresets

    async def _validator(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return []

    instance.app.conversations.register_target_validator("tool", "echo-tool", _validator)
    await ops.create_conversation_route(
        route_name="r1",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-preset",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    monkeypatch.setattr(conv_pkg, "get_conversations_manager", lambda: wired)
    instance.app.tools.register_delete_referee(tool_referees._conversation_route_referee)
    config = await JudgedConfig.build(presets=StoredPresets({}), env={}, tool_extensions={})

    holders = await delete_holders(["echo-preset"], config)
    assert [holder.model_dump() for holder in holders] == [
        {
            "kind": "conversation route",
            "tag": "conversations",
            "name": "r1",
            "locator": {},
            "summary": "conversation route 'r1' targets 'echo-preset'",
            "owned_kind": "routes",
        }
    ]
    # A preset no route targets has no route holder.
    assert await delete_holders(["other-preset"], config) == []


async def test_a_route_bound_to_a_branch_of_the_preset_is_a_delete_holder_naming_the_branch(wired, monkeypatch):
    """A delete removes the preset's extension branch tools too, so a route bound to a branch holds it."""
    import tai42_skeleton.conversations as conv_pkg
    from tai42_skeleton.app import instance, tool_referees
    from tai42_skeleton.operations.holders import JudgedConfig, delete_holders
    from tai42_skeleton.operations.reference_graph import StoredPresets

    async def _validator(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return []

    instance.app.conversations.register_target_validator("tool", "echo-tool", _validator)
    await ops.create_conversation_route(
        route_name="r1",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    monkeypatch.setattr(conv_pkg, "get_conversations_manager", lambda: wired)
    instance.app.tools.register_delete_referee(tool_referees._conversation_route_referee)

    # ``echo-tool`` stands in for a branch the preset ``echo-preset`` binds.
    holders = await delete_holders(
        ["echo-preset", "echo-tool"], await JudgedConfig.build(presets=StoredPresets({}), env={}, tool_extensions={})
    )
    assert [holder.summary for holder in holders] == ["conversation route 'r1' targets 'echo-tool'"]


# -- the route door's order and texts over the route write service ----------------------------


async def test_a_bind_refusal_is_a_422_carrying_the_validator_lines(wired):
    from tai42_skeleton.app import instance

    async def _probe(create: ConversationRouteCreate, candidate: object) -> list[str]:
        return ["probe refusal"]

    instance.app.conversations.register_target_validator("tool", "echo-tool", _probe)
    with pytest.raises(ValidationRejectedError) as caught:
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert str(caught.value) == "probe refusal"
    assert "chat" not in wired.rows


async def test_the_delegation_check_runs_before_the_bind_check(wired, monkeypatch):
    # A caller who may not set the runs_as key reads the delegation refusal: the target's bind
    # check (which would also refuse) never runs.
    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.errors import ForbiddenError

    consulted: list[str] = []

    async def _probe(create: ConversationRouteCreate, candidate: object) -> list[str]:
        consulted.append(create.route_name)
        return ["probe refusal"]

    async def _refuse(caller, kind, runs_as, *, owner=None):
        raise ForbiddenError(f"access denied: may not bind {runs_as!r}")

    instance.app.conversations.register_target_validator("tool", "echo-tool", _probe)
    monkeypatch.setattr(ops, "assert_runs_as_bindable", _refuse)
    with pytest.raises(ForbiddenError, match="may not bind 'svc'"):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert consulted == []
    assert "chat" not in wired.rows


async def test_a_duplicate_channel_claim_reads_the_full_prefixed_text(wired):
    await ops.create_conversation_route(
        route_name="r",
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="i",
    )
    with pytest.raises(BadRequestError) as caught:
        await ops.create_conversation_route(
            route_name="r2",
            door="channel:twilio",
            target_kind="agent",
            target_name="relay",
            runs_as="svc",
            our_identity="i",
        )
    assert str(caught.value) == "invalid conversation route: channel 'twilio' identity 'i' is already routed by 'r'"
    assert "r2" not in wired.rows


async def test_an_uncompilable_start_expr_reads_the_full_prefixed_text(wired):
    with pytest.raises(BadRequestError, match=r"^invalid conversation route: start_expr is refused: "):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            start_expr=TemplatedText(content="{unterminated"),
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert "chat" not in wired.rows


async def test_the_channel_identity_is_stored_canonical(wired):
    await ops.create_conversation_route(
        route_name="line",
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="  +15550001111 ",
    )
    assert wired.rows["line"].our_identity == "+15550001111"


@pytest.mark.parametrize(("overrides", "rule"), DOOR_RULE_REFUSALS)
async def test_the_operation_refuses_each_door_rule_with_a_400(wired, overrides: dict, rule: str):
    # The MCP tool and a direct call bypass the HTTP extractor; the operation validates the same union.
    fields = {"route_name": "line", "target_kind": "agent", "target_name": "relay", "runs_as": "svc", **overrides}
    with pytest.raises(BadRequestError, match=r"^invalid conversation route: ") as caught:
        await ops.create_conversation_route(**fields)
    assert rule in caught.value.message
    assert wired.rows == {}


@pytest.mark.parametrize(
    ("start_expr", "message"),
    [
        (
            TemplatedText(id="broken-payload"),
            "start_expr references stored id 'broken-payload', which could not be rendered",
        ),
        (TemplatedText(content='"{{ oops"'), "start_expr is not a renderable template"),
    ],
)
async def test_create_rejects_a_start_expr_that_cannot_be_rendered(wired, monkeypatch, start_expr, message):
    # A start_expr body with broken Jinja (stored or inline) fails its render at create: a
    # client error naming the field, never an unmapped template-engine error.
    from tai42_skeleton.app import instance

    resources = {"broken-payload": "{{ oops"}
    monkeypatch.setattr(instance.app.storage, "resource_manager", resource_manager_holding(resources))
    held = InMemoryTextStorage.sharing(resources)
    monkeypatch.setattr(instance.app.storage, "provider", held)
    install_stored_file_ownership(monkeypatch, HeldStoredFiles(held))
    with pytest.raises(BadRequestError, match=message):
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            start_expr=start_expr,
            runs_as="svc",
            callback_url="https://example.com/cb",
        )


# -- the runs_as write rule ----------------------------------------------------------


async def _create_api_route(**fields: Any) -> dict[str, Any]:
    return await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        callback_url="https://example.com/cb",
        **fields,
    )


async def test_create_without_runs_as_with_access_control_on_is_refused(wired, monkeypatch):
    from tai42_skeleton.operations import _authority as authority

    set_access_control(monkeypatch, enable=True)
    every_owner_live(monkeypatch)
    monkeypatch.setattr(ops, "assert_runs_as_bindable", authority.assert_runs_as_bindable)
    with bound_caller_identity("root"), pytest.raises(BadRequestError) as refused:
        await _create_api_route()
    assert refused.value.message == "a route needs a key to run as: set runs_as"
    assert "chat" not in wired.rows


async def test_create_naming_runs_as_with_access_control_off_is_refused(wired, monkeypatch):
    from tai42_skeleton.operations import _authority as authority

    set_access_control(monkeypatch, enable=False)
    monkeypatch.setattr(ops, "assert_runs_as_bindable", authority.assert_runs_as_bindable)
    with pytest.raises(BadRequestError) as refused:
        await _create_api_route(runs_as="svc")
    assert refused.value.message == "runs_as names a key the owner does not hold"
    assert "chat" not in wired.rows


async def test_create_naming_no_key_with_access_control_off_stores_none(wired, monkeypatch):
    from tai42_skeleton.operations import _authority as authority

    set_access_control(monkeypatch, enable=False)
    monkeypatch.setattr(ops, "assert_runs_as_bindable", authority.assert_runs_as_bindable)
    await _create_api_route()
    assert wired.rows["chat"].runs_as is None
    assert wired.rows["chat"].runs_as_fingerprint is None


async def test_create_binds_a_session_target_of_the_route_owner(wired, monkeypatch):
    sessions_owned_by(monkeypatch, DEPLOYMENT_PRINCIPAL)
    result = await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="session",
        target_name="s-1",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    assert result["created"] is True
    assert (result["route"]["target_kind"], result["route"]["target_name"]) == ("session", "s-1")


async def test_create_refuses_a_session_target_of_another_principal(wired, monkeypatch):
    sessions_owned_by(monkeypatch, "someone-else")
    with pytest.raises(BadRequestError, match=r"^session s-1 is not yours$") as refused:
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="session",
            target_name="s-1",
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
    assert refused.value.extra == {"field": "target_name"}
    assert wired.rows == {}


def test_the_http_door_answers_a_400_for_a_session_target_not_the_owner_s(wired, monkeypatch):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers import conversations as router

    sessions_owned_by(monkeypatch, "someone-else")
    routes = [Route("/api/conversations/{route_name}", router.create_conversation_route, methods=["POST"])]
    response = TestClient(Starlette(routes=routes)).post(
        "/api/conversations/chat",
        json={
            "door": "api:conversations-messages",
            "target_kind": "session",
            "target_name": "s-1",
            "runs_as": "svc",
            "callback_url": "https://example.com/cb",
        },
    )
    assert response.status_code == 400
    assert response.json() == {"error": "session s-1 is not yours", "field": "target_name"}
    assert wired.rows == {}


def test_the_http_door_names_runs_as_on_its_refusal(wired, monkeypatch):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance
    from tai42_skeleton.operations import _authority as authority

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers import conversations as router

    set_access_control(monkeypatch, enable=False)
    monkeypatch.setattr(ops, "assert_runs_as_bindable", authority.assert_runs_as_bindable)
    routes = [Route("/api/conversations/{route_name}", router.create_conversation_route, methods=["POST"])]
    response = TestClient(Starlette(routes=routes)).post(
        "/api/conversations/chat",
        json={
            "door": "api:conversations-messages",
            "target_kind": "agent",
            "target_name": "relay",
            "runs_as": "svc",
            "callback_url": "https://example.com/cb",
        },
    )
    assert response.status_code == 400
    assert response.json() == {"error": "runs_as names a key the owner does not hold", "field": "runs_as"}
    assert wired.rows == {}


def test_the_http_door_answers_a_400_for_a_door_expr_on_an_agent_target(wired):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers import conversations as router

    routes = [Route("/api/conversations/{route_name}", router.create_conversation_route, methods=["POST"])]
    response = TestClient(Starlette(routes=routes)).post(
        "/api/conversations/chat",
        json={
            "door": "api:conversations-messages",
            "target_kind": "agent",
            "target_name": "relay",
            "runs_as": "svc",
            "callback_url": "https://example.com/cb",
            "extras_expr": {"content": "{}"},
        },
    )
    assert response.status_code == 400
    assert (
        "conversation route chat targets an agent; extras_expr can only shape a tool target's turn"
        in response.json()["error"]
    )
    assert wired.rows == {}
