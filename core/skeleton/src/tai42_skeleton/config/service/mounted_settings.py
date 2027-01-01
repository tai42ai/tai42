"""The write of a connector's mounted server's settings, judged as a manifest write judges an entry's.

The settings are one stored row, not a part of the manifest. The write holds the pipeline's write
exclusion from its read through its persist, so two edits of one row never lose one another, and it is
judged beside the manifest no other writer changes meanwhile.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from tai42_contract.manifest import MCPServerOwnSettings

from tai42_skeleton.config.boundary import refuse_dangling_env_markers
from tai42_skeleton.config.secret_seal import MarkedDocument, seal_resolved_secrets
from tai42_skeleton.config.service.base import _ConfigServiceBase
from tai42_skeleton.config.service.resolution import _environ
from tai42_skeleton.config.service.selection_holders import SelectionChange, refuse_unpicks
from tai42_skeleton.connectors.providers.registry import get_connector
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings, write_mounted_settings
from tai42_skeleton.manifest import union_tool_extensions

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from tai42_skeleton.connectors.managed_listing import MountedServer

    #: Answers settings as they are written over the stored ones, ``None`` for a server with none: the marker of what
    #: nobody changed in its place. A secret in plain text raises
    #: :class:`~tai42_skeleton.config.secret_seal.ResolvedSecretError`.
    type SettingsSeal = Callable[[MountedServerSettings, MountedServerSettings | None], MountedServerSettings]


class _MountedSettingsMixin(_ConfigServiceBase):
    """The pipeline's write stage for a mounted server's settings."""

    async def persist_mounted_settings(
        self, connector_id: str, title: str, edit: Callable[[MountedServer], MountedServerSettings]
    ) -> str | None:
        """Store what ``edit`` makes of the settings of ``connector_id``'s server ``title``; nothing converges here.

        ``edit`` receives the server as it is stored now. Refused with nothing stored: a server the connector no
        longer has (``LookupError``), a secret in plain text
        (:class:`~tai42_skeleton.config.secret_seal.ResolvedSecretError`), a selection that would unpick a
        tool something still uses (:func:`~tai42_skeleton.config.service.selection_holders.refuse_unpicks`), and
        a dangling ``!ENV`` marker or an extension combo that would not bind (``ValueError``).
        Answers the write exclusion's releases that failed after the persist, ``None`` when every one released.
        """
        # Imported here: the connectors' modules reach the config service, which imports this module.
        from tai42_skeleton.connectors.mounted_servers import read_mounted_servers

        async with self._write_exclusion() as span:
            env = self.effective_env({}, await self.deployment_ownership("persist_mounted_settings"))
            server = (await read_mounted_servers(connector_id)).get(title)
            if server is None:
                raise LookupError(title)
            manifest = self._read_preserved_manifest()
            settings = self._settings_seal(manifest, env)(edit(server), server.settings)
            refuse_dangling_env_markers(_document(settings), env)
            # Both are made under the env the workers converge to, which this process may be behind on.
            with _environ(env, stored_env_file=self._stored_env_file()):
                before, edited = replace(server), replace(server, settings=settings)
            await self._refuse_unpicks_of(before, edited, manifest, env)
            await self._refuse_unbindable_extensions_of(edited, env)
            await write_mounted_settings(settings)
        return span.release_error

    async def mounted_settings_seal(self, op_name: str) -> SettingsSeal:
        """The check of secrets for the rows ``op_name`` stores, beside the manifest and the settings held now."""
        env = await self.read_deployment_settings(op_name)
        return self._settings_seal(self._read_preserved_manifest(), env)

    def _settings_seal(self, manifest: Mapping[str, Any], env: Mapping[str, str]) -> SettingsSeal:
        def marked(document: Mapping[str, Any]) -> MarkedDocument:
            with _environ(env, stored_env_file=self._stored_env_file()):
                return MarkedDocument(document, self._resolve(document))

        beside = marked(manifest)

        def sealed(settings: MountedServerSettings, stored: MountedServerSettings | None) -> MountedServerSettings:
            document = _document(settings)
            against = marked({} if stored is None else _document(stored))
            seal_resolved_secrets(document, against, env, beside=[beside])
            return _with_document(settings, document)

        return sealed

    async def _refuse_unbindable_extensions_of(self, server: MountedServer, env: Mapping[str, str]) -> None:
        served = await self._live_surface_checks.served_bases()
        with _environ(env, stored_env_file=self._stored_env_file()):
            extensions = server.config.extensions
            placed = (
                (f"extensions[{tool}][{index}]", tool, combo)
                for tool, combos in extensions.items()
                for index, combo in enumerate(combos)
            )
            self._refuse_unbindable_combos(extensions, placed, served)

    async def _refuse_unpicks_of(
        self, before: MountedServer, after: MountedServer, manifest: Mapping[str, Any], env: Mapping[str, str]
    ) -> None:
        change = SelectionChange(
            name=get_connector(before.ref.connector_id).display_name,
            prefix=before.prefix,
            before=before.config,
            after=after.config,
        )
        of_manifest = self._typed_projection(manifest, env).tool_extensions
        stored = union_tool_extensions([of_manifest, change.before.extensions], {})
        await refuse_unpicks(
            [change], stored, {**of_manifest, **change.after.extensions}, self._admin.served_mcp_names, env
        )


def _document(settings: MountedServerSettings) -> dict[str, Any]:
    """What of ``settings`` a write may change, as plain values."""
    return settings.model_dump(
        mode="json", include={"include", "exclude", "extensions", *MCPServerOwnSettings.model_fields}
    )


def _with_document(settings: MountedServerSettings, document: Mapping[str, Any]) -> MountedServerSettings:
    """The settings of the server ``settings`` is of, holding what ``document`` does."""
    return MountedServerSettings(connector_id=settings.connector_id, sub_service=settings.sub_service, **document)
