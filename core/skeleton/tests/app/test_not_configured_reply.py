"""A plugin's "not configured: set X" refusal reaches the caller at whichever door hit it."""

import asyncio
from collections.abc import Callable

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.presets import PresetBody
from tai42_contract.storage import ObjectStat
from tai42_contract.tools import TemplateRef
from tai42_kit.settings import NotConfiguredError, require, require_secret

from tai42_skeleton.app.error_envelope import install_error_handlers
from tai42_skeleton.app.route_registry import _SpecApp as SpecApp
from tai42_skeleton.operations import (
    BadRequestError,
    OperationRegistry,
    operation,
    operation_metadata_of,
    register_operation_route,
)
from tai42_skeleton.operations._broadcast import FleetBroadcastError, FleetResult
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.presets import authoring
from tai42_skeleton.template.references import assert_templates_stored

from .._fakes.recording_storage import RecordingStorage
from .lifecycle._doubles import _Mixin

_CHANNELS = [
    ("the telegram channel", "CHANNEL_TELEGRAM_BOT_TOKEN"),
    ("the slack channel", "CHANNEL_SLACK_BOT_USER_ID"),
    ("Twilio channel", "CHANNEL_TWILIO_AUTH_TOKEN"),
    ("WhatsApp channel", "CHANNEL_WHATSAPP_APP_SECRET"),
]


def _unset(subject: str, env_var: str) -> Callable[[], None]:
    def hook() -> None:
        require(None, subject, env_var)

    return hook


def _unreachable() -> None:
    raise RuntimeError("connect to db.internal:5432 refused")


def _hook_failure(*hooks: Callable[[], None]) -> Exception:
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(_Mixin()._run_handlers(list(hooks), raise_on_error=True))
    return raised.value


class _UnsetStorage(RecordingStorage):
    async def stat(self, path: str) -> ObjectStat:
        return require(None, "sample storage", "SAMPLE_STORAGE_ROOT")


def _reply(exc: Exception) -> tuple[int, dict]:
    """What a caller reads when a route of the served app raises ``exc``."""

    async def door(_request):
        raise exc

    app = Starlette(routes=[Route("/door", door, methods=["POST"])])
    install_error_handlers(app)
    response = TestClient(app, raise_server_exceptions=False).post("/door")
    return response.status_code, response.json()


def _broadcast(cause: Exception) -> FleetBroadcastError:
    exc = FleetBroadcastError("reload_config", FleetResult(op="reload_config", reachable=True), cause)
    exc.__cause__ = cause
    exc.add_note("the previous plugin environment is restored")
    return exc


@pytest.mark.parametrize(("subject", "env_var"), _CHANNELS)
def test_an_install_whose_hook_is_not_configured_names_the_variable(subject: str, env_var: str):
    status, body = _reply(_broadcast(_hook_failure(_unset(subject, env_var))))

    assert status == 500
    assert body["error"] == (
        f"{subject} is not configured: set {env_var}.\nthe previous plugin environment is restored"
    )
    assert body["report"]["op"] == "reload_config"


@pytest.mark.parametrize(("subject", "env_var"), _CHANNELS)
def test_a_rebuild_with_no_broadcast_names_the_variable(subject: str, env_var: str):
    status, body = _reply(_hook_failure(_unset(subject, env_var)))

    assert (status, body) == (500, {"error": f"{subject} is not configured: set {env_var}."})


@pytest.mark.parametrize(("subject", "env_var"), _CHANNELS)
def test_first_use_of_an_unconfigured_plugin_names_the_variable(subject: str, env_var: str):
    @operation(summary="Use", tags=["sample"], registry=OperationRegistry(), no_body_reason="test fixture")
    async def use() -> dict:
        return {"secret": require_secret(None, subject, env_var)}

    door = register_operation_route(SpecApp(), operation_metadata_of(use), path="/door", method="POST", action="write")
    app = Starlette(routes=[Route("/door", door, methods=["POST"])])
    install_error_handlers(app)
    response = TestClient(app, raise_server_exceptions=False).post("/door", json={})

    assert (response.status_code, response.json()) == (501, {"error": f"{subject} is not configured: set {env_var}."})


@pytest.mark.parametrize("ids", [["a"], ["a", "b"]], ids=["one id", "two ids"])
def test_a_save_that_checks_stored_ids_names_the_variable(ids: list[str]):
    @operation(summary="Save", tags=["sample"], registry=OperationRegistry(), no_body_reason="test fixture")
    async def save() -> dict:
        with definition_door("sample"):
            refs = [TemplateRef(id=resource_id, site="body") for resource_id in ids]
            await assert_templates_stored(_UnsetStorage(), refs, BadRequestError)
        return {}

    door = register_operation_route(SpecApp(), operation_metadata_of(save), path="/door", method="POST", action="write")
    app = Starlette(routes=[Route("/door", door, methods=["POST"])])
    install_error_handlers(app)
    response = TestClient(app, raise_server_exceptions=False).post("/door", json={})

    assert (response.status_code, response.json()) == (
        501,
        {"error": "sample storage is not configured: set SAMPLE_STORAGE_ROOT."},
    )


async def test_a_preset_dry_run_gives_no_verdict_on_the_draft(monkeypatch: pytest.MonkeyPatch):
    async def check(*_args, **_kwargs) -> None:
        await assert_templates_stored(_UnsetStorage(), [TemplateRef(id="a", site="states[0].adapter")], ValueError)

    monkeypatch.setattr(authoring, "check_preset_body", check)
    body = PresetBody(base_tool="echo", description="d")

    with pytest.raises(NotConfiguredError, match="set SAMPLE_STORAGE_ROOT"):
        await authoring._dry_run_body_error(body, name="demo")


def test_every_unconfigured_hook_is_named():
    _, body = _reply(_hook_failure(*(_unset(*channel) for channel in _CHANNELS[:2])))

    assert body["error"].splitlines() == [
        "the telegram channel is not configured: set CHANNEL_TELEGRAM_BOT_TOKEN.",
        "the slack channel is not configured: set CHANNEL_SLACK_BOT_USER_ID.",
    ]


def test_another_hook_error_beside_it_stays_masked():
    _, body = _reply(_broadcast(_hook_failure(_unreachable, _unset(*_CHANNELS[0]))))

    assert "CHANNEL_TELEGRAM_BOT_TOKEN" in body["error"]
    assert "db.internal" not in str(body)


@pytest.mark.parametrize("wrap", [_broadcast, lambda cause: cause], ids=["broadcast", "direct"])
def test_a_hook_failure_of_any_other_kind_is_masked(wrap: Callable[[Exception], Exception]):
    status, body = _reply(wrap(_hook_failure(_unreachable)))

    assert status == 500
    assert body["error"] == "Internal Server Error"
    assert set(body) == {"error", "error_id"}
