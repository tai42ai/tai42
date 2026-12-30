"""The clean-env rule's helpers: an env overlay of the turn's credentials alone, a credential file under the home."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection

from tai42_kit.sessions.credentials import (
    CredentialUnresolvedError,
    home_credential_path,
    placed_env,
)


def _connection(token: str | None) -> ResolvedConnection:
    return ResolvedConnection(
        id="c1",
        connector_id="acme",
        connector_display_name="Acme",
        way="oauth",
        kind="oauth",
        owner="alice",
        shared=False,
        enabled_sub_services=[],
        single=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential=ConnectionCredential(access_token=None if token is None else SecretStr(token)),
    )


def test_the_overlay_holds_the_named_credentials_and_nothing_of_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOST_SECRET", "leak")
    overlay = placed_env(
        {"API_KEY_SETTING": SecretStr("k"), "acme": _connection("t")}, {"API_KEY_SETTING": "API_KEY", "acme": "TOKEN"}
    )
    assert {name: value.get_secret_value() for name, value in overlay.items()} == {"API_KEY": "k", "TOKEN": "t"}


@pytest.mark.parametrize(
    ("credentials", "names", "error"),
    [
        ({}, {"missing": "X"}, CredentialUnresolvedError),
        ({"acme": _connection(None)}, {"acme": "TOKEN"}, CredentialUnresolvedError),
        ({"k": SecretStr("v")}, {"k": "1BAD"}, ValueError),
    ],
)
def test_an_unresolved_or_misnamed_credential_is_refused(credentials: dict, names: dict, error: type) -> None:
    with pytest.raises(error):
        placed_env(credentials, names)


def test_a_credential_file_lives_under_the_home_and_never_in_the_workspace() -> None:
    assert home_credential_path("/home/agent", ".creds/token") == "/home/agent/.creds/token"
    for home, name in [("/workspace", "t"), ("/workspace/x", "t"), ("relative", "t"), ("/home/a", "../t")]:
        with pytest.raises(ValueError, match=r"credential file|never at"):
            home_credential_path(home, name)
