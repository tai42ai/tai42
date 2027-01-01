"""The spec of a published app's sandbox: a version's environment under the publication's sandbox profile."""

from __future__ import annotations

from tai42_contract.publications import PublicationSettings, PublicationVersionBody
from tai42_contract.sandbox import SandboxSessionSpec
from tai42_contract.sandbox.models import PreparedEnvironmentRef

from tai42_skeleton.publications.app_lanes import workspace_key
from tai42_skeleton.publications.app_rows import Lane
from tai42_skeleton.publications.store import PublicationRecord
from tai42_skeleton.sandbox_profiles.resolve import resolve_sandbox_profile
from tai42_skeleton.sessions.network_tier import network_for_person


async def app_session_spec(
    record: PublicationRecord, version: PublicationVersionBody, settings: PublicationSettings, lane: Lane
) -> SandboxSessionSpec:
    """The spec the sandbox of ``lane`` is created or woken with to run ``version``, as the records stand now.

    The profile and the network reach are read as the publication's owner's. A profile out of that reach,
    disabled or gone raises :func:`resolve_sandbox_profile`'s refusal, a network above the owner's reach or the
    deployment ceiling :class:`~tai42_contract.sandbox.SandboxRefusedError`, and a version with no environment
    ``ValueError``.
    """
    if version.environment is None:
        raise ValueError(f"the version of publication {record.name} names no environment")
    owner = record.ownership.owner
    profile = await resolve_sandbox_profile(settings.sandbox_profile, owner=owner)
    return SandboxSessionSpec(
        prepared_environment=PreparedEnvironmentRef(cache_key=version.environment.cache_key),
        home_path=version.environment.home_path,
        workspace_key=workspace_key(record.document_id, lane),
        durability="persistent",
        disk_class=profile.disk_class,
        network=await network_for_person(profile.network, owner, asker=f"publication {record.name}"),
        cpu=profile.cpu,
        memory_mb=profile.memory_mb,
        labels={"publication": str(record.document_id), "owner": owner, "lane": lane},
        ttl_seconds=profile.idle_seconds,
    )


__all__ = ["app_session_spec"]
