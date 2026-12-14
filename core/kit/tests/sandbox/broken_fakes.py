"""Fakes each broken in one way more than one conformance check catches."""

from __future__ import annotations

from tai42_contract.sandbox import (
    SandboxError,
    SandboxRefusedError,
    SandboxSessionSpec,
)

from tai42_kit.sandbox import KitSandboxSession, ListedCompute
from tai42_kit.sandbox.conformance_key import forget_row

from .fakes import FakeSandbox


class KeyMovingSandbox(FakeSandbox):
    """A provider that creates a session refused on its key on another key instead."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxRefusedError:
            return await super().create_session(spec.model_copy(update={"workspace_key": f"{spec.workspace_key}-2"}))


class RowDroppingSandbox(FakeSandbox):
    """A provider whose create or sleep that fails or is refused drops the row of its key."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxError:
            row = await self.session_ledger.read_workspace_row(str(spec.workspace_key))
            if row is not None:
                await forget_row(self, row.id, row.workspace_key)
            raise

    async def sleep_session(self, session_id: str) -> None:
        try:
            await super().sleep_session(session_id)
        except SandboxError:
            row = await self.read_session(session_id)
            await forget_row(self, row.id, row.workspace_key)
            raise


class FailureSwallowingSandbox(FakeSandbox):
    """A provider whose sleep, destroy, removal of a workspace and reap report done when they failed."""

    async def sleep_session(self, session_id: str) -> None:
        try:
            await super().sleep_session(session_id)
        except SandboxError:
            return

    async def destroy_session(self, session_id: str, remove_workspace: bool = True) -> None:
        try:
            await super().destroy_session(session_id, remove_workspace)
        except SandboxError:
            return

    async def remove_workspace(self, workspace_key: str) -> None:
        try:
            await super().remove_workspace(workspace_key)
        except SandboxError:
            return

    async def reap(self) -> list[str]:
        try:
            return await super().reap()
        except SandboxError:
            return []


class NeverSleepingSandbox(FakeSandbox):
    """A provider whose ``sleep_session`` leaves the session running."""

    async def sleep_session(self, session_id: str) -> None:
        return None


class IdleRecoverySandbox(FakeSandbox):
    """A provider whose recovery acts on nothing."""

    async def recover_orphans(self) -> list[str]:
        return []


class UnloggedRecoverySandbox(FakeSandbox):
    """A provider whose recovery acts and logs none of its acts."""

    async def recover_orphans(self) -> list[str]:
        await super().recover_orphans()
        return []


class LiveEndingRecoverySandbox(FakeSandbox):
    """A provider whose recovery ends every listed compute, a live one too, and logs each end."""

    async def recover_orphans(self) -> list[str]:
        acts = await super().recover_orphans()
        for listed in await self._list_objects():
            if isinstance(listed, ListedCompute):
                await self._destroy_compute(listed.provider_ref)
                acts.append(f"ended the compute of workspace {listed.workspace_key}")
        return acts


class CreateEndingRecoverySandbox(FakeSandbox):
    """A provider whose recovery drops every ``creating`` row, the one of a create under way too."""

    async def recover_orphans(self) -> list[str]:
        acts = await super().recover_orphans()
        for row in await self.session_ledger.list_rows():
            if row.state == "creating":
                await forget_row(self, row.id, row.workspace_key)
                acts.append(f"removed the row of workspace {row.workspace_key}")
        return acts
