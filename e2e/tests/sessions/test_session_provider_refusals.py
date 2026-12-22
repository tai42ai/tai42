"""The provider's refusal and failure at the prepare and at the create, read by class on each command that brings a
compute up: an open, a fork's open, a version move and a wake.

The fake kind's script names an image whose name orders the fake provider to refuse or fail an act
(``tai42_e2e_fixtures.sandbox_switches``): a refusal fails the command under the refused act's code
(``prepare_refused``, ``create_refused``), a failure of no refusal's kind under the command's own
(``open_failed``, ``fork_failed``, ``wake_failed``), a claim the prepare had taken removed on either, so the next
prepare of the environment meets the provider at once. A wake whose create finds the workspace lost fails
``create_refused`` with the provider's text, the workspace's files kept and every later wake meeting the same refusal
(on an expired session the ``error`` alone). A sleep the provider fails leaves the compute up: the idle
sleep's under ``sleep_failed``, the expire's under ``expire_failed`` at every walk, the session never read ended by
its log until the walk after the provider's return ends it. The wake and sleep cases run on the clock stack, whose
sessions sleep after ``SESSIONS_CLOCK_IDLE_SECONDS`` idle and expire after
``SESSIONS_CLOCK_LIFETIME_SECONDS``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxDiskLostError
from tai42_kit.sandbox.settings import SandboxSettings

from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS, SESSIONS_CLOCK_LIFETIME_SECONDS
from tai42_e2e.notifications_feed import messages_naming
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_files import file_put
from tai42_e2e.session_log import event, event_names, events, logged_until
from tai42_e2e.session_rows import session_compute, state
from tai42_e2e.session_setup import account, close, opened, person, switch_image, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, workspace_disk

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: How long the clock stack's expiry is waited for.
EXPIRY_DEADLINE = SESSIONS_CLOCK_LIFETIME_SECONDS + 20.0

#: How long the walk's sleep of an idle session is waited for.
SLEEP_DEADLINE = SESSIONS_CLOCK_IDLE_SECONDS + 15.0

#: How long a prepare's claim holds with no renewal: the kit's default, which the sessions stacks keep.
PREPARE_CLAIM_SECONDS = SandboxSettings.model_fields["prepare_timeout_seconds"].default

#: The text the fake kind's failed shutdown reports.
SHUTDOWN_FAILURE = "the engine did not stop"

#: The provider's refusal of a create over a workspace with no marker.
WORKSPACE_LOST = str(SandboxDiskLostError("workspace", None))

#: The file a case puts in the workspace before its compute is lost, and what it holds.
KEPT_FILE = "kept.txt"
KEPT_BYTES = b"kept before the wake"


def _refused(act: str, image: str) -> str:
    return f"the fake provider refuses to {act} {image}"


def _failed(act: str, image: str) -> str:
    return f"the fake provider failed to {act} {image}"


def _lose_the_marker(stack: TaiStack, session_id: str) -> None:
    """Remove the platform's marker from the session's workspace disk: what stands there is no longer known as its."""
    Path(workspace_disk(stack.config.env[ROOT_SETTING], session_id), SESSION_MARKER_NAME).unlink()


def _kept_on_disk(stack: TaiStack, session_id: str) -> bytes:
    """The kept file as the fake provider's workspace disk of the session holds it."""
    return Path(workspace_disk(stack.config.env[ROOT_SETTING], session_id), KEPT_FILE).read_bytes()


@pytest.mark.parametrize(
    ("switch", "code", "act", "refusal"),
    [
        ("prepare-refused", "prepare_refused", "prepare", True),
        ("prepare-failed", "open_failed", "prepare", False),
        ("create-refused", "create_refused", "create", True),
        ("create-failed", "open_failed", "create", False),
    ],
)
async def test_an_open_fails_under_the_refused_act_s_code_or_its_own(
    sessions_stack: TaiStack, uniq: Callable[[str], str], switch: str, code: str, act: str, refusal: bool
) -> None:
    api = person(sessions_stack, uniq)
    image = switch_image(uniq, switch)
    agent = await template(api, uniq, kind_settings={"image": image})
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    failed = await event(api, session_id, "session.failed")
    message = _refused(act, image) if refusal else _failed(act, image)
    assert failed["data"] == {"code": code, "message": message}
    detail = await state(api, session_id, "failed")
    assert (detail["sandbox_session_id"], detail["compute"]) == (None, "none")
    assert "session.opened" not in await event_names(api, session_id)
    await close(api, session_id)


@pytest.mark.parametrize(
    ("switch", "code", "refusal"),
    [("prepare-refused", "prepare_refused", True), ("prepare-failed", "open_failed", False)],
)
async def test_a_prepare_that_raised_after_its_claim_removed_the_claim_so_the_next_open_meets_it_at_once(
    sessions_stack: TaiStack, uniq: Callable[[str], str], switch: str, code: str, refusal: bool
) -> None:
    # A claim left behind would hold the next prepare of the environment for the claim's timeout, far past the wait.
    assert PREPARE_CLAIM_SECONDS > SESSION_DEADLINE
    api = person(sessions_stack, uniq)
    image = switch_image(uniq, switch)
    agent = await template(api, uniq, kind_settings={"image": image})
    message = _refused("prepare", image) if refusal else _failed("prepare", image)
    for _ in range(2):
        session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
        failed = await event(api, session_id, "session.failed", deadline=SESSION_DEADLINE)
        assert failed["data"] == {"code": code, "message": message}
        await close(api, session_id)


@pytest.mark.parametrize(
    ("switch", "code", "refusal"), [("create-refused", "create_refused", True), ("create-failed", "fork_failed", False)]
)
async def test_a_fork_s_open_fails_on_both_logs_under_one_code(
    sessions_stack: TaiStack, uniq: Callable[[str], str], switch: str, code: str, refusal: bool
) -> None:
    api = person(sessions_stack, uniq)
    image = switch_image(uniq, f"{switch}-after-1")
    source = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    failed = await event(api, forked, "session.failed")
    refused = await event(api, source, "error")
    message = _refused("create", image) if refusal else _failed("create", image)
    assert failed["data"] == refused["data"] == {"code": code, "message": message}
    assert "session.forked" not in await event_names(api, source)
    assert (await api.get(f"/api/sessions/{source}"))["state"] == "idle"
    await close(api, source)
    await close(api, forked)


async def test_a_version_move_onto_an_environment_the_provider_refuses_fails_prepare_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    session_id = await opened(api, agent)
    image = switch_image(uniq, "prepare-refused")
    body = {"kind": "e2e-fake-kind", "instructions": "v2", "kind_settings": {"image": image}}
    await api.post(f"/api/agents/{agent}/versions", json=body)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "prepare_refused", "message": _refused("prepare", image)}
    await close(api, session_id)


@pytest.mark.parametrize(
    ("switch", "code", "refusal"), [("create-refused", "create_refused", True), ("create-failed", "wake_failed", False)]
)
async def test_a_wake_fails_under_the_refused_act_s_code_or_its_own(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str], switch: str, code: str, refusal: bool
) -> None:
    api = person(sessions_clock_stack, uniq)
    image = switch_image(uniq, f"{switch}-after-1")
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await event(api, session_id, "session.asleep")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "wake"})
    failed = await event(api, session_id, "session.failed")
    message = _refused("create", image) if refusal else _failed("create", image)
    assert failed["data"] == {"code": code, "message": message}
    assert "turn.started" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_wake_of_an_expired_session_refused_writes_the_error_alone(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image = switch_image(uniq, "create-refused-after-1")
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    await api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md")
    refused = await event(api, session_id, "error")
    assert refused["data"] == {"code": "create_refused", "message": _refused("create", image)}
    assert (await api.get(f"/api/sessions/{session_id}"))["state"] == "expired"
    assert "session.failed" not in await event_names(api, session_id)
    await close(api, session_id)


@pytest.mark.needs("files")
async def test_a_wake_over_a_lost_workspace_fails_create_refused_and_the_next_input_meets_it_again(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await file_put(api, session_id, KEPT_FILE, KEPT_BYTES)
    _lose_the_marker(sessions_clock_stack, session_id)
    await event(api, session_id, "session.asleep")
    for count in (1, 2):
        await api.post(f"/api/sessions/{session_id}/input", json={"text": "wake"})
        failed = await event(api, session_id, "session.failed", count=count)
        assert failed["data"] == {"code": "create_refused", "message": WORKSPACE_LOST}
    assert "turn.started" not in await event_names(api, session_id)
    assert _kept_on_disk(sessions_clock_stack, session_id) == KEPT_BYTES
    await close(api, session_id)


@pytest.mark.needs("files")
async def test_a_wake_of_an_expired_session_over_a_lost_workspace_writes_the_error_alone(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await file_put(api, session_id, KEPT_FILE, KEPT_BYTES)
    _lose_the_marker(sessions_clock_stack, session_id)
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    await api.request_raw("GET", f"/api/sessions/{session_id}/files/{KEPT_FILE}")
    refused = await event(api, session_id, "error")
    assert refused["data"] == {"code": "create_refused", "message": WORKSPACE_LOST}
    assert (await api.get(f"/api/sessions/{session_id}"))["state"] == "expired"
    assert "session.failed" not in await event_names(api, session_id)
    assert _kept_on_disk(sessions_clock_stack, session_id) == KEPT_BYTES
    await close(api, session_id)


async def test_a_sleep_the_provider_fails_leaves_the_compute_up_under_sleep_failed(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image = switch_image(uniq, "sleep-failed")
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))

    # Each walk's sleep fails again, so the log is read up to the first failure: it never goes quiet.
    def to_the_failure(logged: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        return list(logged) if logged[-1]["event"] == "error" else None

    logged = await logged_until(
        api, session_id, to_the_failure, deadline=SLEEP_DEADLINE, message="the failed sleep was never written"
    )
    failed = logged[-1]
    assert failed["data"]["code"] == "sleep_failed"
    assert _failed("sleep", image) in failed["data"]["message"]
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["state"], detail["compute"]) == ("idle", "running")
    names = [frame["event"] for frame in logged]
    assert ("session.failed" in names, "session.asleep" in names) == (False, False)
    await close(api, session_id)
    await state(api, session_id, "closed")


def _codes(logged: list[dict[str, Any]], *names: str) -> list[str]:
    """Each ``kind.shutdown_failed`` and each ``error``'s code among ``names``, in the log's order."""
    return [
        frame["event"] if frame["event"] == "kind.shutdown_failed" else frame["data"]["code"]
        for frame in logged
        if frame["event"] == "kind.shutdown_failed" or (frame["event"] == "error" and frame["data"]["code"] in names)
    ]


@pytest.mark.needs("kind:accounts")
async def test_an_expire_whose_sleep_the_provider_fails_is_written_again_at_every_walk_telling_the_owner_once(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = await account(sessions_clock_stack, uniq)
    image = switch_image(uniq, "sleep-failed")
    script = {"image": image, "hold": True, "fail_at": "shutdown", "fail_text": SHUTDOWN_FAILURE}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")

    def retried(logged: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        return list(logged) if _codes(logged, "expire_failed").count("expire_failed") >= 2 else None

    logged = await logged_until(
        api,
        session_id,
        retried,
        deadline=EXPIRY_DEADLINE + SESSION_DEADLINE,
        message="the failed expire was never written again",
    )
    codes = _codes(logged, "expire_failed")
    # Each walk's expire calls the shutdown again and writes its failure before its own ``expire_failed``.
    assert codes[0] == "kind.shutdown_failed"
    for at, code in enumerate(codes):
        if code == "expire_failed":
            assert codes[at - 1] == "kind.shutdown_failed"
    assert "session.expired" not in [frame["event"] for frame in logged]
    assert await session_compute(api, session_id) == "running"
    assert len(await messages_naming(api, session_id)) == 1
    await close(api, session_id)
    await state(api, session_id, "closed")


@pytest.mark.needs("kind:accounts")
async def test_an_expire_whose_sleep_failed_is_ended_by_the_walk_after_the_provider_s_return_telling_the_owner_once(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = await account(sessions_clock_stack, uniq)
    image = switch_image(uniq, "sleep-failed-for-2")
    script = {"image": image, "hold": True, "fail_at": "shutdown", "fail_text": SHUTDOWN_FAILURE}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")

    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE + 2 * SESSION_DEADLINE)
    logged = await events(api, session_id)
    codes = _codes(logged, "expire_failed")
    # Two walks meet the provider down; the walk after its return ends the session, the shutdown's failure standing.
    assert codes.count("expire_failed") == 2
    assert codes == ["kind.shutdown_failed", "expire_failed"] * 2 + ["kind.shutdown_failed"]
    names = [frame["event"] for frame in logged]
    assert names.count("session.expired") == 1
    last_failure = max(at for at, name in enumerate(names) if name == "kind.shutdown_failed")
    assert last_failure < names.index("session.expired")
    assert await session_compute(api, session_id) == "asleep"
    assert len(await messages_naming(api, session_id)) == 1
    await close(api, session_id)
    await state(api, session_id, "closed")
