"""The prepared environments: prepared once per ``cache_key``, cached, and kept while used.

Their rows and the claim on a key are :mod:`~tai42_kit.sandbox.environment_ledger`'s. A prepare of a
``ready`` key returns its name without work and moves its last use; one that meets a live claim waits
and reads again; a key read with no row, or whose claim lapsed, is prepared, unless its definition fetches
packages while an entry of the reach in force's allow-list did not build: that is refused before any
write. A prepare that fails removes its row and raises.

Every provider names a key's object from the key alone, so only the holder of the key's claim
removes it: the retention, of an environment past it that no session row names, and the recovery, of
one no prepare still holds. A removal's row goes whether or not the object did; an object left
standing then has no row, and the next recovery removes it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentRef, SandboxIsolation

from tai42_kit.sandbox.claims import Claim, raising_renewal, run_under_claim
from tai42_kit.sandbox.create_checks import check_prepare_reach
from tai42_kit.sandbox.environment_ledger import EnvironmentLedger, EnvironmentRow, EnvironmentUseOutcome
from tai42_kit.sandbox.interval_acts import act_on_each
from tai42_kit.sandbox.ledger import SessionLedger
from tai42_kit.sandbox.reach_in_force import reach_in_force

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox

logger = logging.getLogger(__name__)


class PreparedEnvironments:
    """The prepare and the removals of a provider's environments, over their ledger."""

    def __init__(
        self, environments: EnvironmentLedger, sessions: SessionLedger, *, now: Callable[[], datetime]
    ) -> None:
        """Bind to the ledger of the ``environments``, the ``sessions``, whose rows name keys, and the kit's clock."""
        self._ledger = environments
        self._sessions = sessions
        self._now = now

    async def prepare(
        self, sandbox: ManagedSandbox, environment: PreparedEnvironment, *, isolation: SandboxIsolation
    ) -> PreparedEnvironmentRef:
        """Return the name of ``environment``, prepared once under its ``preparing`` claim.

        ``isolation`` is the level the provider's prepare is handed.
        """
        cache_key = environment.cache_key
        settings = sandbox.sandbox_settings()
        while True:
            used = await self._ledger.use(cache_key)
            if used.environment is not None:
                return PreparedEnvironmentRef(cache_key=cache_key)
            if used.outcome is EnvironmentUseOutcome.FREE:
                check_prepare_reach(environment, reach_in_force())
                claim = Claim.new(settings.prepare_timeout_seconds)
                if await self._ledger.take_free(cache_key, claim):
                    await self._build(sandbox, environment, claim, isolation=isolation)
                    return PreparedEnvironmentRef(cache_key=cache_key)
            await asyncio.sleep(settings.prepare_poll_seconds)

    async def _build(
        self, sandbox: ManagedSandbox, environment: PreparedEnvironment, claim: Claim, *, isolation: SandboxIsolation
    ) -> None:
        cache_key = environment.cache_key
        what = f"the prepare of {cache_key}"

        async def _renew() -> bool:
            return await self._ledger.renew(cache_key, claim)

        made = await run_under_claim(
            lambda: sandbox._prepare_environment(
                environment, cache_key, raising_renewal(_renew, what=what), isolation=isolation
            ),
            claim=claim,
            renew=_renew,
            release=lambda ready: self._ledger.write_ready(cache_key, claim, environment=ready),
            abort=lambda: self._ledger.remove_claimed(cache_key, claim),
            what=what,
        )
        logger.info("sandbox prepared environment %s ready at %s", cache_key, made.mount)

    async def list_ready(self) -> list[PreparedEnvironmentRef]:
        """The prepared environments that are ``ready``."""
        return [
            PreparedEnvironmentRef(cache_key=row.cache_key)
            for row in await self._ledger.list_rows()
            if row.state == "ready"
        ]

    async def remove_expired(self, sandbox: ManagedSandbox) -> list[str]:
        """Remove each ``ready`` environment past the retention that no session row names; return their keys."""
        retention = timedelta(seconds=sandbox.sandbox_settings().prepared_environment_retention_seconds)
        horizon = self._now() - retention
        named = {row.cache_key for row in await self._sessions.list_rows() if row.cache_key}

        async def _remove_one(row: EnvironmentRow, removed: list[str]) -> None:
            last_used_at = row.last_used_at
            if last_used_at is None or datetime.fromisoformat(last_used_at) >= horizon:
                return
            claim = _removal_claim(sandbox)
            if await self._ledger.take_unused(row.cache_key, claim, last_used_at=last_used_at):
                await self._remove(sandbox, row.cache_key, claim)
                removed.append(row.cache_key)

        return await act_on_each(
            [row for row in await self._ledger.list_rows() if row.cache_key not in named],
            _remove_one,
            label=lambda row: f"the retention's removal of {row.cache_key}",
            what="sandbox retention",
        )

    async def remove_unheld(self, sandbox: ManagedSandbox, cache_key: str) -> bool:
        """Remove the environment of a key with no row or whose claim lapsed; ``False``, nothing done, on any other."""
        claim = _removal_claim(sandbox)
        if not await self._ledger.take_free(cache_key, claim):
            return False
        await self._remove(sandbox, cache_key, claim)
        return True

    async def _remove(self, sandbox: ManagedSandbox, cache_key: str, claim: Claim) -> None:
        """Remove the key's object, then, whether or not that raised, its row."""

        async def _remove_row_all_the_same() -> None:
            if await self._ledger.remove_claimed(cache_key, claim):
                logger.warning(
                    "sandbox prepared environment %s: its row removed, the removal of its object not finished",
                    cache_key,
                )

        await run_under_claim(
            lambda: sandbox._remove_environment(cache_key),
            claim=claim,
            renew=lambda: self._ledger.renew(cache_key, claim),
            release=lambda _: self._ledger.remove_claimed(cache_key, claim),
            abort=_remove_row_all_the_same,
            what=f"the removal of the prepared environment {cache_key}",
        )


def _removal_claim(sandbox: ManagedSandbox) -> Claim:
    return Claim.new(sandbox.sandbox_settings().create_timeout_seconds)
