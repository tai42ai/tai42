"""Toggle which sub-services are enabled on a connection.

Change the record inline under the lock, or fork a consent OAuth flow when a newly-enabled
sub-service needs scopes the grant does not hold.
"""

from __future__ import annotations

from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.connectors.service import FlowOperation, PatchResult

from tai42_skeleton.connectors.oauth import redirect
from tai42_skeleton.connectors.providers.registry import usable_connector
from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.persistence import load_record_with_blob

from .flow import Flow, start_oauth_flow
from .listing import list_the_acts_entries
from .persist import _persist
from .start import refuse_a_regrant_beside_the_private_one
from .validation import _validate_return_url, _validate_sub_services, resolve_way


def _split_toggled_on(
    record: ConnectionRecord, descriptor: ConnectorDescriptor, to_add: set[str]
) -> tuple[list[str], list[str]]:
    """Split the sub-services toggled ON into those enabled inline and those that need consent.

    Only an ``oauth`` connection has a sign-in to consent at: every toggle of another is inline,
    whatever scopes the connector declares.
    """
    granted = set(record.granted_scopes)
    can_inline: list[str] = []
    needs_consent: list[str] = []
    for sub_id in sorted(to_add):
        if record.kind != "oauth" or set(descriptor.sub_services[sub_id].scopes).issubset(granted):
            can_inline.append(sub_id)
        else:
            needs_consent.append(sub_id)
    return can_inline, needs_consent


async def patch_sub_services(
    *,
    connection_id: str,
    desired: list[str],
    return_url: str | None,
    origin: str,
) -> PatchResult:
    """Toggle which sub-services are enabled.

    Sub-services toggled OFF and those toggled ON whose scopes are already granted are written
    inline, and the entries of the sub-services then enabled are listed with the connection
    (:func:`list_the_acts_entries`); otherwise a ``TOGGLE_SUBSERVICE_ON`` flow is started and the
    authorize URL returned for a consent popup that
    :func:`~tai42_skeleton.connectors.service.connection_service.complete.complete_connect`
    finalises. A consent whose way the connector offers no more, or on a record whose slot another
    connection holds, is refused before anything is written. An inline write claims no slot. An
    unchanged set is refused.
    """
    landing = _validate_return_url(return_url)

    async with connection_lock(connection_id):
        record, started_blob = await load_record_with_blob(connection_id, durable=True)
        entry = await usable_connector(record.connector_id, record.owner)
        descriptor = entry.descriptor
        if not desired:
            raise ValueError("enabled_sub_services must be non-empty")
        _validate_sub_services(descriptor, desired)

        current = set(record.enabled_sub_services)
        desired_set = set(desired)
        if current == desired_set:
            raise ValueError("enabled_sub_services unchanged")

        to_remove = current - desired_set
        can_inline_subs, needs_consent_subs = _split_toggled_on(record, descriptor, desired_set - current)

        # A consent-requiring toggle forks an OAuth flow whose signed state carries this origin, so
        # fail closed on an off-list Origin here — before the inline persist below — so a spoofed
        # Origin never commits a partial sub-service change. An inline-only toggle has no redirect
        # flow and is not gated. The consent's completion claims the connector's slot, so a record
        # whose slot another connection holds is refused here, before any consent.
        way = None
        if needs_consent_subs:
            redirect.validate_origin_allowed(origin)
            way = resolve_way(descriptor, record.way)
            await refuse_a_regrant_beside_the_private_one(entry, record)

        new_enabled = sorted((current - to_remove) | set(can_inline_subs))
        written = new_enabled != sorted(current)
        if written:
            record = record.rewritten({"enabled_sub_services": new_enabled})
            # Compare-and-set against the ciphertext this operation loaded: the lock is best-effort,
            # so a peer (e.g. a token refresh that rotated the refresh token) may have written
            # meanwhile — losing the CAS raises rather than clobbering the peer's record.
            await _persist(record, expected_blob=started_blob)

    if written:
        await list_the_acts_entries(record, entry)
    if way is None:
        return PatchResult(
            connection_id=connection_id,
            enabled_sub_services=new_enabled,
            consent_required=False,
            flow_id=None,
            authorize_url=None,
        )

    result = await start_oauth_flow(
        Flow(
            entry=entry,
            way=way,
            owner=record.owner,
            turned_on=needs_consent_subs,
            return_url=landing,
            origin=origin,
            operation=FlowOperation.TOGGLE_SUBSERVICE_ON,
            record=record,
        )
    )
    return PatchResult(
        connection_id=connection_id,
        enabled_sub_services=new_enabled,
        consent_required=True,
        flow_id=result.flow_id,
        authorize_url=result.authorize_url,
    )
