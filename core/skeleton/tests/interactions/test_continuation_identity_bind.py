"""The ``continuation`` door's bind: every path to a park's delivery ladder runs as the park's captured pair.

With access control on, each path's root — the detached drive, the inline receiver, the kill of an
addressed run, its redelivery off the kill-due record, the give-up — rebinds the identity the park
captured through the one identity builder, so ``acting_principal`` inside every fire is the park's.
A pair the builder refuses ends the park in the door's own form: at the drive's and the give-up's
root the ``failed`` outcome with the one text on the subject, nothing fired, the due record cleared;
at a kill's, the terminal is not re-told and the kill-due record is cleared. A transient fault of the
bind is not a refusal and keeps the kill-due record for the reaper.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    NO_RUN_RESULT,
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_WITHDRAWN,
    AnswerFormat,
    InteractionRequest,
    InteractionResponse,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import DeliveryAddress, RunDelivery, run_delivery

from tai42_skeleton.access_control import policy_version, principal_lifecycle, role_surface, roles
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.authz.refusals import IdentityAuthorityError, IdentityBindError
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.ask.park import resolve_async_continuation
from tai42_skeleton.interactions.giveup_delivery import deliver_park_giveup
from tai42_skeleton.interactions.kill import kill_park
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.access_control_gate import set_access_control, set_execution_gate
from .._fakes.caller_identity import hold_keys_without_store
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._interactions_store import configure_interactions_store
from ..access_control.conftest import FakeAccessControlPg, install_access_control_stores
from ..access_control.conftest import FakeRedis as AccessControlRedis
from ._continuation_support import make_wired, owe_continuation, seed_due
from ._neutral_driver import neutral_driver, park_seams

_OWNER = "acct-owner"
_KEY = "svc-key"
_FINGERPRINT = "fp-1"
_REFUSED_TEXT = "the continuation door's identity cannot be bound: its key is disabled"
_ADDRESS = DeliveryAddress(tool="deliver_tool", context=None)
_SUBJECT = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "p-1"})
_PARK_CONTEXT = StateContext(door="api:conversations-messages", candidates=_SUBJECT, thread="t1", actor="alice")


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


pytestmark = pytest.mark.usefixtures("park_drivers_isolated")


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


@pytest.fixture
def keys(monkeypatch) -> SimpleNamespace:
    """Access control on; the park's key builds as a key its owner minted unless the test refuses it.

    ``keys.refusal`` set makes the builder refuse every key with that exception; ``keys.built``
    records each ``(key, fingerprint)`` the builder was asked for.
    """
    state = SimpleNamespace(refusal=None, built=[])

    async def _build(runs_as: str, *, bound_fingerprint: str, version: int | None = None) -> CallerIdentity:
        state.built.append((runs_as, bound_fingerprint))
        if state.refusal is not None:
            raise state.refusal
        return CallerIdentity(user_id=runs_as, principal=_OWNER, key_fingerprint=bound_fingerprint)

    set_execution_gate(monkeypatch, enable=True)
    hold_keys_without_store(monkeypatch, lambda _key: _OWNER)
    monkeypatch.setattr(execution_module, "build_execution_identity", _build)
    return state


def _disabled_key() -> IdentityAuthorityError:
    return IdentityAuthorityError(
        f"access denied: key {_KEY!r} is disabled", principal=_KEY, defect="is disabled", noun="key"
    )


class _Tools:
    """A ``run_tool`` fake that dispatches by name and records the identity each dispatch runs as."""

    def __init__(self, handlers: dict[str, Any]) -> None:
        self.handlers = handlers
        self.calls: list[dict[str, Any]] = []

    async def run_tool(self, key, arguments, *, offload_sync=False, continues_chain=None):
        identity = get_execution_identity()
        self.calls.append(
            {
                "key": key,
                "principal": acting_principal(),
                "pair": (identity.user_id, identity.key_fingerprint) if identity is not None else None,
            }
        )
        handler = self.handlers.get(key)
        return handler(arguments) if handler is not None else None


def _wire_tools(monkeypatch, handlers: dict[str, Any]) -> _Tools:
    tools = _Tools(handlers)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tools, channels=None, interactions=park_seams()))
    return tools


async def _drive(
    wired, *, delivery: DeliveryAddress | None, receives_outcome: bool = False, session: str | None = None
) -> Any:
    if not receives_outcome:
        await seed_due(wired.store, wired.fake, "iid-1")
    return await continuation_module.drive_and_deliver(
        wired.store,
        identity=_KEY,
        fingerprint=_FINGERPRINT,
        tool="resume_tool",
        interaction_id="iid-1",
        answer={"a": 1},
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        park_context=_PARK_CONTEXT,
        resumer_context=None,
        park_asked_by=("main",),
        delivery=delivery,
        run_delivery_id="rd-1",
        candidates=_SUBJECT,
        receives_outcome=receives_outcome,
        session=session,
    )


async def _continuation_due_gone(wired, interaction_id: str) -> bool:
    later = datetime.now(UTC) + timedelta(days=1)
    return not await wired.fake.hgetall(
        wired.store.continuation_due_key(interaction_id)
    ) and interaction_id not in await wired.store.due_continuations(wired.fake, later)


def _giveup_request(**overrides: Any) -> InteractionRequest:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "interaction_id": "iid-g",
        "group_id": "gg",
        "question": "?",
        "answer_format": AnswerFormat.TEXT,
        "reply_to": "reply:iid-g",
        "created_at": now,
        "timeout_at": now + timedelta(hours=1),
        "mode": "async",
        "continuation_tool": "resume_tool",
        "continuation_identity": _KEY,
        "continuation_state_context": _PARK_CONTEXT,
        "expiry_at": now + timedelta(hours=1),
        "run_delivery_id": "rd-g",
        "delivery": _ADDRESS,
    }
    fields.update(overrides)
    return InteractionRequest(**fields)


async def _answered_addressed_park(wired, iid: str, run_delivery_id: str) -> None:
    """An addressed async park with a subject, answered: its ``running`` membership stands while it drives."""
    now = datetime.now(UTC)
    request = _giveup_request(
        interaction_id=iid, group_id="kg", reply_to=wired.store.reply_key(iid), run_delivery_id=run_delivery_id
    )
    await wired.store.add(
        wired.fake,
        request,
        idle_ttl=86400,
        continuation_fingerprint=_FINGERPRINT,
        thread_id=None,
        to="user",
        delivery=_ADDRESS,
        run_delivery_id=run_delivery_id,
    )
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id=iid, answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )


async def _hold_on_a_driver(iid: str) -> None:
    await neutral_driver().park(iid)


def _parks_key(wired) -> str:
    return wired.store.subject_parks_key("agent", "a", "person", "p-1")


# --- the ladder runs as the park's captured pair on every path -------------------------------


async def test_a_detached_drive_and_its_address_fire_run_as_the_parks_pair(wired, monkeypatch, keys):
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: {"ok": 1}})
    await _drive(wired, delivery=_ADDRESS)
    assert [(c["key"], c["principal"], c["pair"]) for c in tools.calls] == [
        ("resume_tool", _OWNER, (_KEY, _FINGERPRINT)),
        ("deliver_tool", _OWNER, (_KEY, _FINGERPRINT)),
    ]
    assert keys.built == [(_KEY, _FINGERPRINT)]


async def test_an_inline_receivers_drive_runs_as_the_parks_pair(wired, monkeypatch, keys):
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: {"ok": 1}})
    assert await _drive(wired, delivery=None, receives_outcome=True) == {"ok": 1}
    assert [(c["key"], c["principal"], c["pair"]) for c in tools.calls] == [
        ("resume_tool", _OWNER, (_KEY, _FINGERPRINT))
    ]


async def test_a_kill_of_an_addressed_run_and_its_redelivery_fire_as_the_parks_pair(wired, monkeypatch, keys):
    tools = _wire_tools(monkeypatch, {})
    calls = {"n": 0}

    async def _not_ready_once(_node: str, _reason: str) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("not torn down yet")

    await neutral_driver(on_end=_not_ready_once).park("k1")
    await _answered_addressed_park(wired, "k1", "rd-k1")

    await kill_park(wired.fake, wired.store, "k1", "kg", reason="cancelled")
    assert tools.calls == []
    await wired.fake.zadd(wired.store.kill_due_index_key, {"k1": 0})
    assert await reaper_module.redeliver_due_kills_once() == 1

    assert [(c["key"], c["principal"], c["pair"]) for c in tools.calls] == [
        ("deliver_tool", _OWNER, (_KEY, _FINGERPRINT))
    ]


async def test_a_direct_kill_of_an_addressed_run_fires_as_the_parks_pair(wired, monkeypatch, keys):
    tools = _wire_tools(monkeypatch, {})
    await _hold_on_a_driver("k2")
    await _answered_addressed_park(wired, "k2", "rd-k2")

    await kill_park(wired.fake, wired.store, "k2", "kg", reason="cancelled")

    assert [(c["key"], c["principal"], c["pair"]) for c in tools.calls] == [
        ("deliver_tool", _OWNER, (_KEY, _FINGERPRINT))
    ]


async def test_the_give_up_fires_as_the_parks_pair(wired, monkeypatch, keys):
    tools = _wire_tools(monkeypatch, {})
    await deliver_park_giveup(
        wired.store, await owe_continuation(wired, _giveup_request(), fingerprint=_FINGERPRINT), at_bound=False
    )
    assert [(c["key"], c["principal"], c["pair"]) for c in tools.calls] == [
        ("deliver_tool", _OWNER, (_KEY, _FINGERPRINT))
    ]


# --- a refused pair at the drive's and the give-up's root ------------------------------------


async def test_a_refused_detached_drive_ends_failed_on_its_subject_and_is_never_redelivered(
    wired, monkeypatch, keys, caplog
):
    keys.refusal = _disabled_key()
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: {"ok": 1}})

    with caplog.at_level(logging.ERROR, logger=continuation_module.__name__):
        assert await _drive(wired, delivery=_ADDRESS) is NO_RUN_RESULT

    assert tools.calls == []
    outcome = await wired.store.claim_outcome(wired.fake, run_completion_id("rd-1"))
    assert outcome is not None
    assert outcome.status == "failed"
    assert outcome.result == {"tai42:identity_unbound": _REFUSED_TEXT}
    assert await _continuation_due_gone(wired, "iid-1")
    assert [rec.levelno for rec in caplog.records if _REFUSED_TEXT in rec.getMessage()] == [logging.ERROR]


async def test_a_refused_inline_drive_propagates_the_text_and_clears_the_due_record(wired, monkeypatch, keys):
    keys.refusal = _disabled_key()
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: {"ok": 1}})
    await seed_due(wired.store, wired.fake, "iid-1")

    with pytest.raises(IdentityBindError, match=_REFUSED_TEXT):
        await _drive(wired, delivery=None, receives_outcome=True)

    assert tools.calls == []
    assert await _continuation_due_gone(wired, "iid-1")


async def test_the_answer_to_a_session_s_ask_reaches_the_session_whose_identity_is_refused(wired, monkeypatch, keys):
    keys.refusal = _disabled_key()
    tools = _wire_tools(monkeypatch, {})

    await _drive(wired, delivery=None, session="s-1")

    assert [(c["key"], c["pair"]) for c in tools.calls] == [("resume_tool", (None, None))]
    assert await _continuation_due_gone(wired, "iid-1")


async def test_a_refused_give_up_ends_the_park_through_its_driver_and_failed_on_its_subject(wired, monkeypatch, keys):
    keys.refusal = _disabled_key()
    tools = _wire_tools(monkeypatch, {})
    driver = neutral_driver()
    await driver.park("iid-g")

    await deliver_park_giveup(
        wired.store, await owe_continuation(wired, _giveup_request(), fingerprint=_FINGERPRINT), at_bound=False
    )

    assert [(run, failure.message) for run, failure in driver.given_up] == [("iid-g", _REFUSED_TEXT)]
    assert tools.calls == []
    outcome = await wired.store.claim_outcome(wired.fake, run_completion_id("rd-g"))
    assert outcome is not None
    assert outcome.status == "failed"
    assert outcome.result == {"tai42:identity_unbound": _REFUSED_TEXT}


# --- a refused pair at a kill's ---------------------------------------------------------------


@pytest.mark.parametrize("terminal", [PARK_COMPLETION_WITHDRAWN, PARK_COMPLETION_FAILED])
async def test_a_refused_kill_tells_nothing_leaves_the_subject_and_is_never_redelivered(
    wired, monkeypatch, keys, caplog, terminal
):
    keys.refusal = _disabled_key()
    tools = _wire_tools(monkeypatch, {})
    await _hold_on_a_driver("kr")
    await _answered_addressed_park(wired, "kr", "rd-kr")
    assert await wired.fake.smembers(_parks_key(wired))

    with caplog.at_level(logging.ERROR):
        await kill_park(wired.fake, wired.store, "kr", "kg", reason="cancelled", terminal=terminal)

    assert tools.calls == []
    assert await wired.fake.smembers(_parks_key(wired)) == set()
    assert await wired.store.claim_outcome(wired.fake, run_completion_id("rd-kr")) is None
    assert not await wired.fake.hgetall(wired.store.kill_due_key("kr"))
    assert await reaper_module.redeliver_due_kills_once() == 0
    (logged,) = [rec for rec in caplog.records if _REFUSED_TEXT in rec.getMessage()]
    assert logged.levelno == logging.ERROR
    assert all(part in logged.getMessage() for part in ("kr", "rd-kr", terminal, "deliver_tool"))


async def test_a_transient_bind_fault_at_a_kill_keeps_the_record_for_the_reaper(wired, monkeypatch, keys):
    keys.refusal = ConnectionError("policy store unreachable")
    tools = _wire_tools(monkeypatch, {})
    await _hold_on_a_driver("kt")
    await _answered_addressed_park(wired, "kt", "rd-kt")

    await kill_park(wired.fake, wired.store, "kt", "kg", reason="cancelled")

    assert tools.calls == []
    assert await wired.fake.hgetall(wired.store.kill_due_key("kt"))
    keys.refusal = None
    await wired.fake.zadd(wired.store.kill_due_index_key, {"kt": 0})
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert [c["key"] for c in tools.calls] == ["deliver_tool"]
    assert not await wired.fake.hgetall(wired.store.kill_due_key("kt"))


# --- access control off: the deployment's own identity is captured and rebound ---------------


async def test_a_park_captured_with_access_control_off_rebinds_as_the_deployment(wired, monkeypatch):
    set_execution_gate(monkeypatch, enable=False)
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: {"ok": 1}})
    token = set_resume_continuation_tool("resume_tool")
    try:
        with run_delivery(RunDelivery("rd-off", None)):
            async with bind_execution_identity(None, bound_fingerprint=None, door="api:tools", owner=None):
                binding = resolve_async_continuation()
    finally:
        reset_resume_continuation_tool(token)
    assert (binding.continuation_identity, binding.continuation_fingerprint) == (DEPLOYMENT_PRINCIPAL, "")
    assert binding.continuation_identity is not None

    await continuation_module.drive_and_deliver(
        wired.store,
        identity=binding.continuation_identity,
        fingerprint=binding.continuation_fingerprint,
        tool="resume_tool",
        interaction_id="iid-off",
        answer={"a": 1},
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        park_context=None,
        resumer_context=None,
        park_asked_by=(),
        delivery=None,
        run_delivery_id="rd-off",
        candidates=None,
        receives_outcome=True,
    )
    assert [(c["key"], c["principal"], c["pair"]) for c in tools.calls] == [
        ("resume_tool", DEPLOYMENT_PRINCIPAL, (DEPLOYMENT_PRINCIPAL, ""))
    ]


# --- access control on: a park captured with it off rebinds under the deployment's own live grant ---


@pytest.fixture
async def deployment_grant(monkeypatch) -> FakeAccessControlPg:
    """Access control on over a faked store holding the deployment's own principal, seeded as the boot seeds it."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    install_access_control_stores(monkeypatch, pg, AccessControlRedis())
    roles_store = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: roles_store)
    await role_surface.seed_default_roles()
    await principal_lifecycle.seed_deployment_principal(roles.EDITOR_ROLE)
    return pg


async def _drive_inline_as_the_deployment(wired) -> Any:
    return await continuation_module.drive_and_deliver(
        wired.store,
        identity=DEPLOYMENT_PRINCIPAL,
        fingerprint="",
        tool="resume_tool",
        interaction_id="iid-dep",
        answer={"a": 1},
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        park_context=None,
        resumer_context=None,
        park_asked_by=(),
        delivery=None,
        run_delivery_id="rd-dep",
        candidates=None,
        receives_outcome=True,
    )


async def test_with_access_control_on_a_deployment_park_rebinds_under_its_live_grant(
    wired, monkeypatch, deployment_grant
):
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: {"ok": 1}})

    assert await _drive_inline_as_the_deployment(wired) == {"ok": 1}

    assert [(c["key"], c["principal"], c["pair"]) for c in tools.calls] == [
        ("resume_tool", DEPLOYMENT_PRINCIPAL, (DEPLOYMENT_PRINCIPAL, ""))
    ]


async def test_with_access_control_on_a_deployment_park_is_refused_once_its_principal_is_disabled(
    wired, monkeypatch, deployment_grant
):
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: {"ok": 1}})
    async with access_control_store().principal_guard_txn() as guard:
        await guard.set_disabled(DEPLOYMENT_PRINCIPAL, True)
    await policy_version.bump_policy_version()

    with pytest.raises(IdentityBindError) as refused:
        await _drive_inline_as_the_deployment(wired)

    assert str(refused.value) == "the continuation door's identity cannot be bound: its principal is disabled"

    assert tools.calls == []
