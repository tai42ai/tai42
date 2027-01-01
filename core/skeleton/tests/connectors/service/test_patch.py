"""Toggle enabled sub-services: inline add/remove, the consent fork when scopes are
missing, the compare-and-set loser, and the origin allow-list gate."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.connectors.providers import SubServiceDescriptor
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import patch
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services
from tai42_skeleton.connectors.service.connection_service.persist import ConcurrentConnectionUpdateError
from tai42_skeleton.connectors.store.persistence import load_record_with_blob

from ..conftest import CID, make_form_record, make_form_stdio_descriptor, make_oauth_record
from .conftest import ORIGIN, form_multi_descriptor, install_in_place


async def test_patch_unchanged_raises(harness):
    records, _, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID, enabled_sub_services=["mail"])
    with pytest.raises(ValueError, match="unchanged"):
        await patch_sub_services(
            connection_id=CID,
            desired=["mail"],
            return_url="/x",
            origin=ORIGIN,
        )


async def test_patch_inline_add_when_scopes_granted(harness):
    records, _, _, events, _ = harness
    # cal scope already granted → inline add, no consent.
    records[CID] = make_oauth_record(
        connection_id=CID,
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read", "mail.send", "cal.read"],
    )
    result = await patch_sub_services(
        connection_id=CID,
        desired=["mail", "cal"],
        return_url="/x",
        origin=ORIGIN,
    )
    assert result.consent_required is False
    assert "cal" in result.enabled_sub_services
    assert events["listings"] == [(["acme_cal", "acme_mail"], CID, None)]


async def test_patch_inline_add_ignores_off_list_origin(harness):
    """An inline-only PATCH (cal's scope already granted → no consent fork, no
    redirect flow) is NOT gated on the redirect allow-list — an off-list Origin
    still commits the inline change."""
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record(
        connection_id=CID,
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read", "mail.send", "cal.read"],
    )
    result = await patch_sub_services(
        connection_id=CID,
        desired=["mail", "cal"],
        return_url="/x",
        origin="https://evil.com",
    )
    assert result.consent_required is False
    assert "cal" in result.enabled_sub_services
    assert store.puts


async def test_patch_removal_toggles_off(harness):
    records, _, _, events, _ = harness
    records[CID] = make_oauth_record(
        connection_id=CID,
        enabled_sub_services=["mail", "cal"],
        granted_scopes=["mail.read", "mail.send", "cal.read"],
    )
    result = await patch_sub_services(
        connection_id=CID,
        desired=["mail"],
        return_url="/x",
        origin=ORIGIN,
    )
    assert result.consent_required is False
    assert result.enabled_sub_services == ["mail"]
    # The inline write lists the sub-services the connection enables after it.
    assert events["listings"] == [(["acme_mail"], CID, None)]


async def test_patch_interleaved_writers_loser_raises_instead_of_clobbering(harness, monkeypatch):
    """Two writers race the same connection with the lock unavailable (the fake
    lock never serialises, mirroring the fail-open Redis-outage posture): the
    writer whose persist runs second loses the compare-and-set, raises
    ConcurrentConnectionUpdateError, and leaves the winner's record untouched."""
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record(
        connection_id=CID,
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read", "mail.send", "cal.read"],
    )

    loser_loaded = asyncio.Event()
    loser_may_persist = asyncio.Event()
    loads = {"count": 0}
    unpaused_load = load_record_with_blob

    async def gated_load(cid, **kwargs):
        result = await unpaused_load(cid, **kwargs)
        loads["count"] += 1
        if loads["count"] == 1:
            # First writer pauses between its load and its persist so the
            # second writer can commit in that window.
            loser_loaded.set()
            await park_until(loser_may_persist)
        return result

    monkeypatch.setattr(patch, "load_record_with_blob", gated_load)

    loser = asyncio.ensure_future(
        patch_sub_services(
            connection_id=CID,
            desired=["mail", "cal"],
            return_url="/x",
            origin=ORIGIN,
        )
    )
    await wait_reached(loser_loaded, "the loser's load")

    winner = await patch_sub_services(
        connection_id=CID,
        desired=["cal"],
        return_url="/x",
        origin=ORIGIN,
    )
    assert winner.enabled_sub_services == ["cal"]
    winner_blob = store.blobs[CID]

    loser_may_persist.set()
    with pytest.raises(ConcurrentConnectionUpdateError, match="re-read the connection and retry"):
        await loser

    # The loser wrote nothing: the winner's blob is intact.
    assert store.blobs[CID] == winner_blob


async def test_patch_off_list_origin_persists_nothing(harness):
    """A consent-requiring PATCH (cal's scope is not yet granted, so it forks an
    OAuth flow) with an off-list Origin fails closed BEFORE the inline persist
    or flow start — the store and the flow state stay untouched, so no partial sub-service change leaks. The typed
    RedirectUriNotAllowedError (an OAuthError) surfaces for the router to map to 400."""
    records, store, _flows, events, _ = harness
    records[CID] = make_oauth_record(
        connection_id=CID,
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read", "mail.send"],
    )
    with pytest.raises(oauth_client.RedirectUriNotAllowedError):
        await patch_sub_services(
            connection_id=CID,
            desired=["mail", "cal"],
            return_url="/x",
            origin="https://evil.com",
        )
    assert store.puts == []
    assert events["state_put"] == []


async def test_patch_of_a_connector_no_longer_installed_is_out_of_reach(harness):
    records, _, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID, enabled_sub_services=["mail"])

    registry.reset_registry()
    with pytest.raises(ConnectorOutOfReachError, match="connector acme is not yours or does not exist"):
        await patch_sub_services(
            connection_id=CID,
            desired=["mail", "cal"],
            return_url="/x",
            origin=ORIGIN,
        )


async def test_patch_consent_fork_when_scopes_missing(harness):
    records, _, _flows, events, _ = harness
    # cal scope NOT granted → consent flow.
    records[CID] = make_oauth_record(
        connection_id=CID,
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read", "mail.send"],
    )
    result = await patch_sub_services(
        connection_id=CID,
        desired=["mail", "cal"],
        return_url="/connectors",
        origin=ORIGIN,
    )
    assert result.consent_required is True
    assert result.flow_id is not None
    assert result.authorize_url is not None
    # Nothing was written inline: the consent flow's completion lists.
    assert events["listings"] == []


async def test_patch_form_toggles_on_inline_ignoring_scopes(harness):
    """A form connection has no OAuth consent flow, so toggling a sub-service ON
    is always inline — even when that sub-service declares scopes the record never
    granted (the consent-fork path is reserved for kind == "oauth")."""
    records, _, _flows, _, _ = harness
    install_in_place(form_multi_descriptor())
    records[CID] = make_form_record(
        connection_id=CID,
        connector_id="formmulti",
        config_values={},
        enabled_sub_services=["main"],
    )
    result = await patch_sub_services(
        connection_id=CID,
        desired=["main", "extra"],
        return_url="/x",
        origin=ORIGIN,
    )
    assert result.consent_required is False
    assert result.flow_id is None
    assert "extra" in result.enabled_sub_services


async def test_patch_refuses_unlaunchable_sub_service_before_saving(harness):
    """Toggling ON a sub-service whose launch command the resolver refuses (a
    ``pkg_version`` that would read as a launcher flag) is rejected at validation,
    before the record is saved."""
    records, store, _, _, _ = harness
    base = make_form_stdio_descriptor()
    install_in_place(
        base.model_copy(
            update={
                "pkg_version": "-evil",
                "sub_services": {
                    **base.sub_services,
                    "lookup": SubServiceDescriptor(id="lookup", display_name="Lookup", entry_point="tai-mcp-lookup"),
                },
            }
        )
    )
    records[CID] = make_form_record(connection_id=CID, enabled_sub_services=["search"])
    with pytest.raises(ValueError, match="pkg_version"):
        await patch_sub_services(
            connection_id=CID,
            desired=["search", "lookup"],
            return_url="/x",
            origin=ORIGIN,
        )
    assert store.puts == []
