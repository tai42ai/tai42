"""The account events that take a messaging account out of use, written on its connections."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_kit.settings import reset_all_settings

import tai42_channel_whatsapp.inbound  # noqa: F401  (route registration side-effect)

from .conftest import CONNECTION_ID, WABA_ID, make_connection, signed_request

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_APP_ID = "app-1"
_SECOND = "00000000-0000-4000-8000-000000000002"
_REVOKED = "00000000-0000-4000-8000-000000000003"
_OTHER_ACCOUNT = "00000000-0000-4000-8000-000000000004"
_REMOVED = "WhatsApp reported PARTNER_APP_UNINSTALLED: the business removed the app from this account."
_DISABLED = "WhatsApp reported DISABLED_UPDATE: this WhatsApp Business account is disabled."


@pytest.fixture(autouse=True)
def app_and_connections(whatsapp_env: None, stub_app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's app, and beside the default connection: one more, a revoked one, another account's."""
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_ID", _APP_ID)
    reset_all_settings()
    stub_app.connectors.hold(make_connection(_SECOND, "222", state="error"))
    stub_app.connectors.hold(make_connection(_REVOKED, "333", state="revoked"))
    stub_app.connectors.hold(make_connection(_OTHER_ACCOUNT, "444", waba_id="WABA-200"))


def _account_update(value: dict[str, Any], *, entry_id: str = WABA_ID, field: str = "account_update") -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": entry_id, "time": 1739321024, "changes": [{"field": field, "value": value}]}],
    }


def _uninstalled(app_id: str = _APP_ID) -> dict[str, Any]:
    waba_info = {"waba_id": WABA_ID, "owner_business_id": "biz-1", "partner_app_id": app_id}
    return {"event": "PARTNER_APP_UNINSTALLED", "waba_info": waba_info}


def _ban(state: str) -> dict[str, Any]:
    return {"event": "DISABLED_UPDATE", "ban_info": {"waba_ban_state": state, "waba_ban_date": "June 17, 2026"}}


async def test_the_apps_removal_is_written_on_every_standing_connection_of_the_account_it_names(handler, stub_app):
    result = await handler(signed_request(_account_update(_uninstalled(), entry_id="partner-business")))

    assert result.status_code == 200
    assert stub_app.connectors.error_writes == [(CONNECTION_ID, _REMOVED), (_SECOND, _REMOVED)]


async def test_a_disabled_account_is_written_on_every_standing_connection_of_its_entry(handler, stub_app):
    result = await handler(signed_request(_account_update(_ban("DISABLE"))))

    assert result.status_code == 200
    assert stub_app.connectors.error_writes == [(CONNECTION_ID, _DISABLED), (_SECOND, _DISABLED)]


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(_uninstalled("another-app"), id="another-apps-removal"),
        pytest.param({"event": "PARTNER_APP_UNINSTALLED"}, id="a-removal-naming-no-app"),
        pytest.param(_ban("SCHEDULE_FOR_DISABLE"), id="a-disable-to-come"),
        pytest.param(_ban("REINSTATE"), id="a-reinstated-account"),
        pytest.param({"event": "DISABLED_UPDATE", "ban_info": "odd"}, id="a-ban-of-an-odd-shape"),
        pytest.param({"event": "PARTNER_ADDED", "waba_info": {"waba_id": WABA_ID}}, id="another-event"),
    ],
)
async def test_an_event_that_leaves_the_account_in_use_writes_nothing(value, handler, stub_app):
    result = await handler(signed_request(_account_update(value)))

    assert result.status_code == 200
    assert stub_app.connectors.error_writes == []
    assert stub_app.connectors.reads == []


async def test_an_apps_removal_writes_nothing_where_the_deployment_names_no_app(
    handler, stub_app, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("CHANNEL_WHATSAPP_APP_ID")
    reset_all_settings()

    await handler(signed_request(_account_update({"event": "PARTNER_APP_UNINSTALLED", "waba_info": {}})))

    assert stub_app.connectors.error_writes == []


async def test_the_same_value_under_another_field_writes_nothing(handler, stub_app):
    result = await handler(signed_request(_account_update(_ban("DISABLE"), field="account_alerts")))

    assert result.status_code == 200
    assert stub_app.connectors.error_writes == []


async def test_a_failed_write_fails_the_batch_so_the_event_comes_again(
    handler, stub_app, monkeypatch: pytest.MonkeyPatch
):
    async def write_error(connection_id: str, text: str) -> None:
        raise RuntimeError("connection store unavailable")

    monkeypatch.setattr(stub_app.connectors, "write_error", write_error)

    with pytest.raises(RuntimeError, match="connection store unavailable"):
        await handler(signed_request(_account_update(_ban("DISABLE"))))
