"""The build step: this process's generation is built from what a write leaves, and the write stored over it.

The one place a config the server cannot start with is refused, in the words its caller reads.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from tai42_kit.utils.error_text import named_error_text

from tai42_skeleton.app.bus.models import LocalApplyResult, OpOutcome
from tai42_skeleton.app.discarded_build import is_discarded_build_failure
from tai42_skeleton.app.lifecycle.errors import start_failure_caller_text
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.config.service.base import _ConfigServiceBase
from tai42_skeleton.config.service.results import BroadcastStart, BuiltGeneration, PersistedChange
from tai42_skeleton.config.service.validation import validated_manifest

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from tai42_skeleton.app.bus.worker_bus import WorkerBus
    from tai42_skeleton.config.deployment_env import DeploymentOwnership
    from tai42_skeleton.config.service.exclusion import WriteSpan
    from tai42_skeleton.manifest import Manifest

logger = logging.getLogger(__name__)


def _refusal_cause(failure: Exception) -> str:
    """What a write whose build raised ``failure`` tells its caller: the words written for the caller, else its id.

    A failure not written for the caller may carry internal detail, so it is logged whole under a
    fresh ``error_id`` and the caller reads that id.
    """
    text = start_failure_caller_text(failure)
    if text is not None:
        return text
    error_id = uuid4().hex
    logger.error("a step of the start failed with a config being saved [error_id=%s]", error_id, exc_info=failure)
    return f"a step of the start failed; the server log says why (error_id {error_id})"


class _BuildMixin(_ConfigServiceBase):
    """The build step every write of the pipeline crosses, between its last check and its broadcast."""

    async def _build_and_persist(
        self,
        env: Mapping[str, str],
        read_document: Callable[[], dict[str, Any]],
        ownership: DeploymentOwnership,
        span: WriteSpan,
        *,
        revalidate: Callable[[], Awaitable[object]],
        persist: Callable[[], dict[str, Any] | None],
    ) -> PersistedChange:
        """Build this process's generation from the env and the PRESERVED manifest a write leaves, then store the write.

        A service that broadcasts reads the census first, so the build cannot age out what the
        broadcast is judged against. The build is a re-importing reload body
        (:meth:`ReloadGate.run`): ``revalidate`` runs first in it, on the serving loop, so no await
        stands between a write's last validation and its build, and ``read_document`` answers the
        manifest once ``env`` is applied. ``persist``, the write's store call, answers the manifest
        it stored, ``None`` for a write of the env alone. It runs over the proven build, with no
        await before the swap that follows it; then the exclusion ``span`` is released, before the
        previous generation is retired. A bus member swaps the build in; any other process proves
        it, stores and discards it; a process with no generation to build stores the write unproven.

        A build refused and discarded raises :class:`UnstartableConfigError` in the words written for
        the caller (:func:`_refusal_cause`); a ``persist`` that raises discards the build and is raised
        as itself; either way nothing is stored and nothing is swapped. What the reload raises once
        the write is stored is the answer's ``failure``, which the broadcast tail raises.
        """
        bus = cast("WorkerBus", self._bus)
        start: BroadcastStart | None = None
        if self._broadcasts:
            writer = bus.member_identity
            at_start, pinned = await self._census_at_start(writer, "reload_config", targets=None)
            start = BroadcastStart(writer, at_start, pinned)
        stored: list[dict[str, Any] | None] = []

        def read_manifest() -> Manifest:
            document = read_document()
            return validated_manifest(self._resolve(document), document)

        async def build() -> dict[str, Any] | None:
            await revalidate()
            return await self._admin.reload_from(
                env,
                read_manifest,
                ownership=ownership,
                persist=lambda: stored.append(persist()),
                settled=span.release,
            )

        result: dict[str, Any] | None = None
        failure: Exception | None = None
        try:
            result = await reload_gate.run(build, reimports=True)
        except Exception as raised:
            if is_discarded_build_failure(raised):
                raise UnstartableConfigError(_refusal_cause(raised)) from raised
            if not stored:
                raise
            failure = raised
        local: LocalApplyResult | None = None
        if start is not None and bus.identity.member:
            if failure is not None:
                local = LocalApplyResult(outcome=OpOutcome.failed, error=named_error_text(failure))
            elif result is not None:
                local = LocalApplyResult(outcome=OpOutcome.applied, payload=result)
        built = BuiltGeneration(result, local, start, failure)
        return PersistedChange(stored[0], built, span.release_error)
