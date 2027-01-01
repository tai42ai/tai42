"""The ``conversations`` backup section: the export excludes each row's
``callback_secret``; the import re-mints one per ``api`` row and surfaces it in
``new_callback_secrets``, while asserting the runs_as key is still live.

The live-key assertion runs for real: a scan that REFUSES a named key stands in for a
key revoked since the backup was taken."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.conversations import ApiConversationRoute, ChannelConversationRoute, ConversationRoute, channel_door
from tai42_contract.media_formats import ConversionLine
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.app.build import build_app
from tai42_skeleton.authz.execution import RunsAsScan
from tai42_skeleton.authz.refusals import IdentityAuthorityError
from tai42_skeleton.authz.token_free import TokenFreeConditionError
from tai42_skeleton.conversations import backup
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.target_validators import TargetBindValidatorRegistry

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .conftest import ROUTE_OWN_SETTINGS, RoutingRowsManager


class _NoopScan:
    """A scan every key clears — the live-key assertion is pinned by the refusing scans
    below, so the rows here are about the export/import shape."""

    async def assert_usable(self, kind, runs_as, *, bound_fingerprint):
        return None


class _RefusingScan:
    """A scan that refuses ONE named key, the way the live gate refuses a key that was
    revoked and re-minted (its live fingerprint no longer matches the row's) — every
    other key clears, so a refusal is shown to be per row."""

    refused = "revoked"
    error: Exception = IdentityAuthorityError(
        "access denied: key 'revoked' has no policy", principal="revoked", defect="has no policy", noun="key"
    )

    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    async def assert_usable(self, kind, runs_as, *, bound_fingerprint):
        assert kind == "route"
        self.seen.append((runs_as, bound_fingerprint))
        if runs_as == self.refused:
            raise self.error


class _ConditionRefusingScan(_RefusingScan):
    """The scan's other per-row refusal: a key whose policy condition no background turn
    could evaluate."""

    error = TokenFreeConditionError("condition reads an identity claim beyond a tokenless fire")


@pytest.fixture
def wired(monkeypatch, process_app_bound):
    manager = RoutingRowsManager()
    monkeypatch.setattr(backup, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(backup, "RunsAsScan", _NoopScan)
    return manager


def _api_route(name: str, secret: str, runs_as: str = "svc") -> ConversationRoute:
    return ApiConversationRoute(
        owner=runs_as,
        route_name=name,
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as=runs_as,
        callback_url="https://example.com/cb",
        runs_as_fingerprint="fp-1",
        callback_secret=secret,
    )


#: The target fields of a row that carries a program.
_TOOL_TARGET = {"target_kind": "tool", "target_name": "echo"}


def _channel_route(name: str) -> ConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name=name,
        door="channel:twilio",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        our_identity="+15550001111",
        runs_as_fingerprint="fp-1",
    )


async def test_export_excludes_the_callback_secret(wired):
    await wired.put_route(_api_route("chat", "live-secret"))
    payload = await backup.export_conversation_routes()
    assert payload["routes"][0]["route_name"] == "chat"
    assert "callback_secret" not in payload["routes"][0]
    # The fingerprint IS exported (import re-asserts the live key against it).
    assert payload["routes"][0]["runs_as_fingerprint"] == "fp-1"


async def test_import_remints_secret_and_surfaces_it(wired):
    # The export shape carries no secret.
    row = _api_route("chat", "old").model_dump(mode="json")
    del row["callback_secret"]
    payload = {"routes": [row]}

    report = await backup.import_conversation_routes(payload)
    assert report.created == 1
    assert len(report.details["new_callback_secrets"]) == 1
    entry = report.details["new_callback_secrets"][0]
    assert entry["route_name"] == "chat"
    # The re-minted secret is now the stored one.
    assert wired.rows["chat"].callback_secret == entry["callback_secret"]
    assert entry["callback_secret"]


async def test_import_channel_row_carries_no_secret(wired):
    payload = {"routes": [_channel_route("line").model_dump(mode="json")]}
    report = await backup.import_conversation_routes(payload)
    assert report.created == 1
    assert report.details["new_callback_secrets"] == []
    assert wired.rows["line"].callback_secret is None


async def test_round_trip_preserves_every_field_but_the_secret(monkeypatch):
    source = RoutingRowsManager()
    await source.put_route(_api_route("chat", "live-secret").model_copy(update=ROUTE_OWN_SETTINGS))
    monkeypatch.setattr(backup, "RunsAsScan", _NoopScan)
    monkeypatch.setattr(backup, "get_conversations_manager", lambda: source)
    payload = await backup.export_conversation_routes()

    # Restore into a fresh store.
    restored = RoutingRowsManager()
    monkeypatch.setattr(backup, "get_conversations_manager", lambda: restored)
    report = await backup.import_conversation_routes(payload)

    assert report.created == 1
    row = restored.rows["chat"]
    assert row.target_name == "relay"
    assert row.runs_as == "svc"
    assert row.callback_url == "https://example.com/cb"
    assert row.model_dump(include=set(ROUTE_OWN_SETTINGS)) == ROUTE_OWN_SETTINGS
    # The secret is a fresh mint, not the pre-export one.
    assert row.callback_secret
    assert row.callback_secret != "live-secret"


async def test_an_export_and_a_restore_keep_a_route_s_conversions(wired):
    lines = [ConversionLine(from_format="application/pdf", to_format="text/plain")]
    await wired.put_route(_channel_route("line").model_copy(update={"conversions": lines}))
    payload = await backup.export_conversation_routes()
    wired.rows.clear()

    report = await backup.import_conversation_routes(payload)

    assert report.created == 1
    assert wired.rows["line"].conversions == lines


@pytest.mark.parametrize(
    ("to_formats", "words"),
    [
        pytest.param(
            ["text/plain", "image/png"],
            "application/pdf is converted by two lines: a place has one line per from-format",
            id="two lines of one from-format",
        ),
        pytest.param(["application/pdf"], "the two formats are the same", id="two equal formats"),
    ],
)
async def test_import_rejects_a_row_whose_lines_have_a_wrong_form_and_writes_the_others(
    wired, to_formats: list[str], words: str
):
    lines = [{"from_format": "application/pdf", "to_format": to_format} for to_format in to_formats]
    wrong = _api_route("wrong", "old").model_dump(mode="json") | {"conversions": lines}
    good = _api_route("good", "old").model_dump(mode="json")
    for row in (wrong, good):
        del row["callback_secret"]

    report = await backup.import_conversation_routes({"routes": [wrong, good]})

    assert (report.skipped, report.created) == (1, 1)
    [error] = report.errors
    assert error.startswith("route 'wrong': ")
    assert words in error
    assert set(wired.rows) == {"good"}


async def test_import_rejects_a_malformed_envelope(wired):
    with pytest.raises(ValueError, match="missing the required 'routes'"):
        await backup.import_conversation_routes({})
    with pytest.raises(ValueError, match="'routes' must be a list"):
        await backup.import_conversation_routes({"routes": {}})


async def test_import_rejects_a_row_missing_its_fingerprint(wired):
    bad = {
        "route_name": "chat",
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "callback_url": "https://example.com/cb",
        # runs_as_fingerprint missing
    }
    report = await backup.import_conversation_routes({"routes": [bad]})
    assert report.skipped == 1
    assert report.errors
    assert "chat" not in wired.rows


async def test_import_rejects_a_row_breaking_its_model_naming_the_rule_never_the_row(wired):
    row = {"kind": "api", "route_name": "r1", "target_kind": "tool", "target_name": "echo", "api_token": "s3cr3t-token"}
    report = await backup.import_conversation_routes({"routes": [row]})
    assert report.skipped == 1
    [error] = report.errors
    assert error.startswith("route 'r1': ")
    assert "s3cr3t-token" not in error
    assert "input_value=" not in error
    assert "errors.pydantic.dev" not in error


async def test_export_empty_without_a_backend(monkeypatch):
    from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager

    monkeypatch.setattr(
        backup, "get_conversations_manager", lambda: InMemoryConversationsManager(ConversationsSettings())
    )
    assert await backup.export_conversation_routes() == {"routes": []}


async def test_a_backend_less_deployment_restores_its_own_empty_backup(monkeypatch):
    # A backend-less host exports empty and restores as a clean no-op, not a section
    # failure on every full restore.
    from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager

    monkeypatch.setattr(
        backup, "get_conversations_manager", lambda: InMemoryConversationsManager(ConversationsSettings())
    )
    report = await backup.import_conversation_routes({"routes": []})
    assert report.created == 0
    assert report.skipped == 0
    assert report.errors == []


async def test_a_backend_less_deployment_refuses_to_restore_actual_rows(monkeypatch):
    from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager

    monkeypatch.setattr(
        backup, "get_conversations_manager", lambda: InMemoryConversationsManager(ConversationsSettings())
    )
    row = _channel_route("line").model_dump(mode="json")
    with pytest.raises(RuntimeError, match="require the redis conversations backend"):
        await backup.import_conversation_routes({"routes": [row]})


# -- the restore-time write rule ------------------------------------------------


async def test_import_with_access_control_off_rejects_a_keyed_row_and_restores_a_keyless_one(wired, monkeypatch):
    # With access control off the owner is the deployment, which holds no key: a row naming
    # one is refused on its own with the write rule's text; a row naming none restores.
    monkeypatch.setattr(backup, "RunsAsScan", RunsAsScan)
    set_execution_gate(monkeypatch, enable=False)
    keyed = _channel_route("keyed").model_dump(mode="json")
    keyless = {**_channel_route("keyless").model_dump(mode="json"), "runs_as": None, "runs_as_fingerprint": None}
    keyless["our_identity"] = "+15550002222"

    report = await backup.import_conversation_routes({"routes": [keyed, keyless]})

    assert report.errors == ["route 'keyed': runs_as names a key the owner does not hold"]
    assert report.skipped == 1
    assert report.created == 1
    assert set(wired.rows) == {"keyless"}
    assert wired.rows["keyless"].runs_as is None
    assert wired.rows["keyless"].runs_as_fingerprint is None


# -- the restore-time live-key assertion --------------------------------------


def _use_scan(monkeypatch, scan) -> None:
    monkeypatch.setattr(backup, "RunsAsScan", lambda: scan)


async def test_import_skips_a_row_whose_runs_as_key_is_no_longer_live(wired, monkeypatch):
    # The row's key was reminted since the backup, so the scan refuses it: that row is
    # rejected on its own while its live-key sibling still restores.
    scan = _RefusingScan()
    _use_scan(monkeypatch, scan)
    dead = _api_route("account", "old", runs_as=_RefusingScan.refused).model_dump(mode="json")
    live = _api_route("chat", "old").model_dump(mode="json")
    for row in (dead, live):
        del row["callback_secret"]

    report = await backup.import_conversation_routes({"routes": [dead, live]})

    assert report.skipped == 1
    assert report.created == 1
    assert any("account" in error and "has no policy" in error for error in report.errors)
    assert "account" not in wired.rows  # the refused row was never written
    assert "chat" in wired.rows
    # Only the restored row got a secret, and each row was asserted against the
    # fingerprint the backup pinned for it.
    assert [entry["route_name"] for entry in report.details["new_callback_secrets"]] == ["chat"]
    assert scan.seen == [(_RefusingScan.refused, "fp-1"), ("svc", "fp-1")]


async def test_import_skips_a_row_whose_key_condition_no_background_turn_can_evaluate(wired, monkeypatch):
    scan = _ConditionRefusingScan()
    _use_scan(monkeypatch, scan)
    row = _api_route("account", "old", runs_as=_ConditionRefusingScan.refused).model_dump(mode="json")
    del row["callback_secret"]

    report = await backup.import_conversation_routes({"routes": [row]})

    assert report.skipped == 1
    assert report.created == 0
    assert any("identity claim" in error for error in report.errors)
    assert wired.rows == {}


async def test_import_propagates_a_scan_failure_that_is_not_the_rows_own_defect(wired, monkeypatch):
    # A store read that blows up is the SECTION's failure, never a per-row rejection
    # that quietly drops the route.
    class _BrokenScan:
        async def assert_usable(self, kind, runs_as, *, bound_fingerprint):
            raise RuntimeError("the policy store is unreachable")

    _use_scan(monkeypatch, _BrokenScan())
    row = _api_route("chat", "old").model_dump(mode="json")
    del row["callback_secret"]

    with pytest.raises(RuntimeError, match="policy store is unreachable"):
        await backup.import_conversation_routes({"routes": [row]})
    assert wired.rows == {}


async def test_import_skips_a_row_claiming_a_live_channel_identity(wired):
    # A backup taken before a rename restores the OLD name alongside the live row; two
    # rows on one identity make every inbound message to it unresolvable.
    await wired.put_route(_channel_route("sms-first"))
    renamed = _channel_route("sms-line").model_dump(mode="json")

    report = await backup.import_conversation_routes({"routes": [renamed]})

    assert report.created == 0
    assert report.skipped == 1
    assert "is routed by sms-first" in report.errors[0]
    assert set(wired.rows) == {"sms-first"}


async def test_import_skips_the_second_of_two_colliding_rows_in_one_payload(wired):
    first = _channel_route("line-a").model_dump(mode="json")
    # The same identity in a different spelling: the claim is matched canonically.
    second = _channel_route("line-b").model_dump(mode="json") | {"our_identity": "  +15550001111 "}

    report = await backup.import_conversation_routes({"routes": [first, second]})

    assert report.created == 1
    assert report.skipped == 1
    assert "is routed by line-a" in report.errors[0]
    assert set(wired.rows) == {"line-a"}


async def test_import_replaces_a_row_on_the_identity_it_already_holds(wired):
    # A row keeps its own claim across a restore, and its old pair is freed for another
    # row. Replacing an existing route is an OVERWRITE (skip would leave line-a as it is).
    await wired.put_route(_channel_route("line-a"))
    moved = _channel_route("line-a").model_dump(mode="json") | {"our_identity": "+15559999999"}
    taking_over = _channel_route("line-b").model_dump(mode="json")

    report = await backup.import_conversation_routes({"routes": [moved, taking_over]}, "overwrite")

    assert report.errors == []
    assert report.skipped == 0
    assert wired.rows["line-a"].our_identity == "+15559999999"
    assert wired.rows["line-b"].our_identity == "+15550001111"


async def test_import_under_skip_leaves_existing_route_and_its_secret_untouched(wired):
    # An unchanged re-import under skip (the default) must NOT re-mint an existing
    # route's callback secret — re-minting would break every live signer.
    await wired.put_route(_api_route("chat", "live-secret"))
    row = _api_route("chat", "ignored").model_dump(mode="json")
    del row["callback_secret"]

    report = await backup.import_conversation_routes({"routes": [row]})

    assert report.created == 0
    assert report.updated == 0
    assert report.details["skipped_existing"] == 1
    assert report.details["new_callback_secrets"] == []
    # The live secret is preserved verbatim, not re-minted.
    assert wired.rows["chat"].callback_secret == "live-secret"


async def test_import_under_overwrite_replaces_route_and_remints_secret(wired):
    # Overwrite is the deliberate replace: the row is rewritten and its api secret
    # re-minted, surfaced in new_callback_secrets for redistribution.
    await wired.put_route(_api_route("chat", "live-secret"))
    row = _api_route("chat", "ignored").model_dump(mode="json")
    del row["callback_secret"]

    report = await backup.import_conversation_routes({"routes": [row]}, "overwrite")

    assert report.updated == 1
    assert report.details["skipped_existing"] == 0
    assert len(report.details["new_callback_secrets"]) == 1
    new_secret = report.details["new_callback_secrets"][0]["callback_secret"]
    assert wired.rows["chat"].callback_secret == new_secret
    assert new_secret != "live-secret"


class _BindCheckApp:
    """A minimal app exposing the tool registry and the validator registry the route bind check reads,
    with a validator on the base tool ``gated`` that refuses every route."""

    class _Tools:
        def base_of(self, name: str) -> str:
            return name

    def __init__(self) -> None:
        self.tools = _BindCheckApp._Tools()
        self.preset_manager = SimpleNamespace(is_registered=lambda _name: False)
        self._target_validator_registry = TargetBindValidatorRegistry()

        async def _refuse(create, candidate_body):
            return [f"tool {create.target_name!r} refuses this route"]

        self._target_validator_registry.register("tool", "gated", _refuse)

    def target_validator(self, target_kind, target_name):
        return self._target_validator_registry.get(target_kind, target_name)


async def test_import_rejects_a_row_whose_target_fails_the_bind_check(wired, monkeypatch):
    """A restored row whose target cannot bind — its owner's validator refuses it — is a per-row rejection in the
    report, never written, the SAME bind check the create door runs."""
    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance, "_app", _BindCheckApp())

    row = ApiConversationRoute(
        owner="svc",
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="gated",
        runs_as="svc",
        callback_url="https://example.com/cb",
        runs_as_fingerprint="fp-1",
    ).model_dump(mode="json")
    del row["callback_secret"]

    report = await backup.import_conversation_routes({"routes": [row]})
    assert report.created == 0
    assert report.skipped == 1
    assert any("tool 'gated' refuses this route" in err for err in report.errors)
    assert "chat" not in wired.rows


# -- the route write service on restore: per-row refusals, canonical claims, section failure ----


class _RelayBindApp:
    """A minimal app with an empty validator registry."""

    def __init__(self) -> None:
        self.storage = SimpleNamespace(provider=None)
        self._target_validator_registry = TargetBindValidatorRegistry()

    def target_validator(self, target_kind, target_name):
        return self._target_validator_registry.get(target_kind, target_name)


class _FlipRefusingManager(RoutingRowsManager):
    """A store whose existing row ``held`` holds threads on its door: a restore that flips that
    route's door is refused by the store's own write, the way the live store refuses it."""

    async def put_route(self, route: ConversationRoute) -> bool:
        from tai42_skeleton.conversations.managers.base_conversations_manager import DoorFlipRefusedError

        current = self.rows.get(route.route_name)
        if route.route_name == "held" and current is not None and current.door != route.door:
            raise DoorFlipRefusedError(route.route_name, current.door, route.door, held=2)
        return await super().put_route(route)


@pytest.mark.usefixtures("process_app_bound")
async def test_a_door_flip_refused_by_the_store_is_a_per_row_skip_and_the_next_row_restores(monkeypatch):
    manager = _FlipRefusingManager()
    monkeypatch.setattr(backup, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(backup, "RunsAsScan", _NoopScan)
    await manager.put_route(_api_route("held", "live-secret"))
    flipped = _channel_route("held").model_dump(mode="json")
    nxt = _api_route("next", "ignored").model_dump(mode="json")

    report = await backup.import_conversation_routes({"routes": [flipped, nxt]}, "overwrite")

    assert report.skipped == 1
    assert report.errors == [
        "route 'held': conversation route 'held' holds 2 thread(s) on its 'api:conversations-messages' door"
    ]
    assert report.created == 1
    assert manager.rows["held"].door == "api:conversations-messages"
    assert "next" in manager.rows


async def test_a_route_bind_refusal_is_a_per_row_skip_with_its_lines_and_the_next_row_restores(wired, monkeypatch):
    from tai42_skeleton.app import instance

    async def _probe(create, candidate) -> list[str]:
        return ["probe refusal"] if create.route_name == "r1" else []

    app = _RelayBindApp()
    app._target_validator_registry.register("agent", "relay", _probe)
    monkeypatch.setattr(instance, "_app", app)
    first = _api_route("r1", "x").model_dump(mode="json")
    second = _api_route("r2", "x").model_dump(mode="json")

    report = await backup.import_conversation_routes({"routes": [first, second]})

    assert report.errors == ["route 'r1': probe refusal"]
    assert report.skipped == 1
    assert report.created == 1
    assert set(wired.rows) == {"r2"}


async def test_a_restored_channel_route_stores_the_canonical_identity(wired):
    row = _channel_route("line").model_dump(mode="json") | {"our_identity": "  +15550001111 "}

    report = await backup.import_conversation_routes({"routes": [row]})

    assert report.created == 1
    assert wired.rows["line"].our_identity == "+15550001111"


async def test_a_restored_channel_route_naming_an_unregistered_channel_restores(wired, monkeypatch):
    # Restore never judges a row against the live registries: a route whose channel no plugin
    # registered is written, any reply its channel declared with it, and stays loud at send.
    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance.app._channel_registry, "_channels", {})
    assert instance.app.channels.names() == []
    worded = {"visit_over": {"de": "Ihr Besuch ist zu Ende."}}
    row = _channel_route("line").model_dump(mode="json") | {"door": channel_door("ghost"), "reply_texts": worded}

    report = await backup.import_conversation_routes({"routes": [row]})

    assert report.created == 1
    assert wired.rows["line"].door == channel_door("ghost")
    assert wired.rows["line"].reply_texts.model_dump() == worded


async def test_a_restored_agent_route_carrying_a_tool_target_only_program_is_refused_per_row(gated, wired):
    bad = _api_route("bad", "x").model_dump(mode="json") | {"resume_expr": {"content": "null"}}
    good = _api_route("good", "x").model_dump(mode="json")

    with bound_caller_identity("root", is_admin=True):
        report = await backup.import_conversation_routes({"routes": [bad, good]})

    assert report.skipped == 1
    [error] = report.errors
    assert "conversation route bad targets an agent; resume_expr can only shape a tool target's turn" in error
    assert set(wired.rows) == {"good"}


async def test_a_restored_route_with_an_uncompilable_reply_expr_is_refused_per_row(gated, wired):
    bad = _api_route("bad", "x").model_dump(mode="json") | _TOOL_TARGET | {"reply_expr": {"content": ".["}}
    good = _api_route("good", "x").model_dump(mode="json")

    with bound_caller_identity("root", is_admin=True):
        report = await backup.import_conversation_routes({"routes": [bad, good]})

    assert report.skipped == 1
    assert len(report.errors) == 1
    assert report.errors[0].startswith("route 'bad': reply_expr is refused: ")
    assert set(wired.rows) == {"good"}


async def test_a_store_fault_while_writing_a_route_fails_the_section(monkeypatch):
    # A store or transport failure is never a per-row skip: it propagates out of the importer.
    class _DownManager(RoutingRowsManager):
        async def put_route(self, route: ConversationRoute) -> bool:
            raise ConnectionError("redis down")

    manager = _DownManager()
    monkeypatch.setattr(backup, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(backup, "RunsAsScan", _NoopScan)

    with pytest.raises(ConnectionError, match="redis down"):
        await backup.import_conversation_routes({"routes": [_api_route("chat", "x").model_dump(mode="json")]})
    assert manager.rows == {}


@pytest.mark.parametrize("fault_class", ["StatesError", "StatesNotConfiguredError"])
async def test_a_states_fault_inside_the_bind_check_fails_the_section(wired, monkeypatch, fault_class):
    # A target validator that reads the states store and meets a store fault: the section fails,
    # never a per-row skip naming the fault as the route's refusal.
    from tai42_contract.states import errors as states_errors

    from tai42_skeleton.app import instance

    fault = getattr(states_errors, fault_class)("store down")

    async def _reads_states(create, candidate) -> list[str]:
        raise fault

    app = _RelayBindApp()
    app._target_validator_registry.register("agent", "relay", _reads_states)
    monkeypatch.setattr(instance, "_app", app)

    with pytest.raises(type(fault), match="store down"):
        await backup.import_conversation_routes({"routes": [_api_route("chat", "x").model_dump(mode="json")]})
    assert wired.rows == {}


async def test_a_states_refusal_inside_the_bind_check_is_a_per_row_skip(wired, monkeypatch):
    # A target validator whose own check meets a binding refusal of the states store (a state the
    # target reads is not declared) refuses that row; the next row restores.
    from tai42_contract.states.errors import StateNotFoundError

    from tai42_skeleton.app import instance

    async def _reads_states(create, candidate) -> list[str]:
        if create.route_name == "r1":
            raise StateNotFoundError("state 'ghost' is not declared")
        return []

    app = _RelayBindApp()
    app._target_validator_registry.register("agent", "relay", _reads_states)
    monkeypatch.setattr(instance, "_app", app)
    rows = [_api_route(name, "x").model_dump(mode="json") for name in ("r1", "r2")]

    report = await backup.import_conversation_routes({"routes": rows})

    assert report.errors == ["route 'r1': state 'ghost' is not declared"]
    assert report.skipped == 1
    assert set(wired.rows) == {"r2"}


async def test_a_restored_route_naming_an_id_the_store_lacks_is_refused_per_row(wired, monkeypatch):
    from tests._fakes.memory_storage import InMemoryTextStorage

    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance.app._storage_registry, "_provider", InMemoryTextStorage({}))
    bad = _api_route("bad", "x").model_dump(mode="json") | _TOOL_TARGET | {"reply_expr": {"id": "jq/reply"}}
    good = _api_route("good", "x").model_dump(mode="json")

    report = await backup.import_conversation_routes({"routes": [bad, good]})

    assert report.errors == ["route 'bad': stored id 'jq/reply' at reply_expr is not a stored template"]
    assert report.skipped == 1
    assert set(wired.rows) == {"good"}


@pytest.fixture
def gated(monkeypatch) -> Iterator[MemoryStoredFileOwnership]:
    """The app's real template manager and use check, access control on, records in memory."""
    with tai42_app.bound(build_app()):
        yield stage_gated_stored_files(monkeypatch)


async def test_an_admin_s_restore_of_a_route_naming_another_maker_s_private_programs_renders_none_of_them(gated, wired):
    stage_stored_file(gated, "x/start", "{message: .message}", owner="x")
    stage_stored_file(gated, "x/reply", ".result.reply // null", owner="x")
    row = _api_route("held", "x").model_dump(mode="json") | {
        **_TOOL_TARGET,
        "start_expr": {"id": "x/start"},
        "reply_expr": {"id": "x/reply"},
    }

    with bound_caller_identity("root", is_admin=True):
        report = await backup.import_conversation_routes({"routes": [row]})

    assert report.errors == []
    stored = wired.rows["held"]
    assert (stored.start_expr.id, stored.reply_expr.id) == ("x/start", "x/reply")
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    assert [call for call in provider.calls if call[0] != "stat"] == []


async def test_the_route_door_renders_and_compiles_a_stored_program_as_its_owner(gated, wired):
    from tai42_skeleton.conversations.route_writes import RouteWriteRefusedError, write_route

    stage_stored_file(gated, "x/reply", ".[", owner="x")
    route = _api_route("door", "x").model_copy(update={**_TOOL_TARGET, "reply_expr": TemplatedText(id="x/reply")})

    with bound_caller_identity("x"), pytest.raises(RouteWriteRefusedError, match=r"^reply_expr is refused: "):
        await write_route(route, manager=wired)
    assert wired.rows == {}


async def test_an_inline_include_of_another_maker_s_private_file_is_refused_at_the_door_and_restored(gated, wired):
    from tai42_skeleton.conversations.route_writes import RouteWriteRefusedError, write_route

    stage_stored_file(gated, "x/part", ".result.reply // null", owner="x")
    including = '{% include "x/part" %}'
    door = _api_route("door", "x").model_copy(update={**_TOOL_TARGET, "reply_expr": TemplatedText(content=including)})
    with bound_caller_identity("q"), pytest.raises(RouteWriteRefusedError) as refused:
        await write_route(door, manager=wired)
    assert str(refused.value) == "stored id 'x/part' at reply_expr is not a stored template"

    held = _api_route("held", "x").model_dump(mode="json") | _TOOL_TARGET | {"reply_expr": {"content": including}}
    gone = (
        _api_route("gone", "x").model_dump(mode="json")
        | _TOOL_TARGET
        | {"reply_expr": {"content": '{% include "x/absent" %}'}}
    )
    with bound_caller_identity("root", is_admin=True):
        report = await backup.import_conversation_routes({"routes": [held, gone]})
    assert report.errors == ["route 'gone': stored id 'x/absent' at reply_expr is not a stored template"]
    assert set(wired.rows) == {"held"}


@pytest.mark.parametrize(
    "sharing", [{}, {"visibility": "shared", "shared_with": ["root"]}], ids=["private", "shared-with-the-restorer"]
)
async def test_an_admin_s_restore_of_a_route_whose_inline_body_computes_its_include_name_renders_nothing(
    gated, wired, sharing
):
    stage_stored_file(gated, "x/part", ".result.reply // null", owner="x", **sharing)
    row = (
        _api_route("held", "x").model_dump(mode="json")
        | _TOOL_TARGET
        | {"reply_expr": {"content": '{% include "x/pa" ~ "rt" %}'}}
    )
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    reads_before = len(provider.calls)

    with bound_caller_identity("root", is_admin=True):
        report = await backup.import_conversation_routes({"routes": [row]})

    assert report.errors == []
    assert wired.rows["held"].reply_expr == TemplatedText(content='{% include "x/pa" ~ "rt" %}')
    assert [call for call in provider.calls[reads_before:] if call[0] != "stat"] == []
