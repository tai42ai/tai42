"""The marketplace writers map the config pipeline's refusals of a composed manifest by type.

A schema break of the composed document is the typed compose fault (a 500), its text the
pipeline's value-free one; any other refusal of the pipeline keeps its writer's 400 type.
"""

from __future__ import annotations

import copy
from typing import Any, override

import pytest
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.config.service.validation import validated_manifest
from tai42_skeleton.marketplace.env_apply import EnvWrite, apply_provides_change
from tai42_skeleton.marketplace.errors import InstallEnvError, ManifestComposeError, ManifestRefusedError
from tai42_skeleton.marketplace.manifest_apply import persist_composed

_SECRET = "s3cr3t-header-value"


class _Pipeline(ConfigService):
    """The pipeline's write stages over ``document``: the mutator, then the schema, then ``refusal``."""

    def __init__(self, document: dict[str, Any], refusal: Exception | None = None) -> None:
        self._document = document
        self._refusal = refusal

    def _validate(self, mutator: Any) -> None:
        document = copy.deepcopy(self._document)
        mutator(document)
        validated_manifest(document, document)
        if self._refusal is not None:
            raise self._refusal

    @override
    async def persist_change(self, mutator: Any) -> Any:
        self._validate(mutator)
        raise AssertionError

    @override
    async def apply_env_and_change(
        self, prepare: Any, *, manifest_pointer: str | None = None, judge_setting_values: bool = True
    ) -> Any:
        _changes, mutator = await prepare({})
        self._validate(mutator)
        raise AssertionError


def _break_schema(document: dict[str, Any]) -> None:
    document["mcp"] = [{"config": {"url": "http://x", "headers": {"Authorization": _SECRET}}}]


def _keep(document: dict[str, Any]) -> None:
    return None


def _env_spec() -> PluginSpec:
    return PluginSpec.model_validate(
        {
            "spec_version": 1,
            "namespace": "tai42",
            "name": "pg-mcp",
            "version": "1.0.0",
            "description": "A managed MCP server.",
            "license": "Apache-2.0",
            "categories": ["dev"],
            "provides": [
                {
                    "kind": "mcp-server",
                    "name": "postgres",
                    "mcp": {"command": "pg-mcp-server", "env": {"PG_USER": "!ENV ${GUARD_PG_USER}"}},
                    "description": "d",
                }
            ],
        }
    )


async def test_persist_composed_maps_a_schema_break_to_the_compose_fault_with_a_value_free_text() -> None:
    with pytest.raises(ManifestComposeError) as exc:
        await persist_composed(_Pipeline({}), _break_schema)

    assert str(exc.value) == "the composed manifest is invalid: mcp.0.title: Field required"
    assert _SECRET not in str(exc.value)


async def test_persist_composed_keeps_another_refusal_a_refusal_of_the_manifest() -> None:
    with pytest.raises(ManifestRefusedError, match=r"^tools\.0\.extensions\.echo: refused$"):
        await persist_composed(_Pipeline({}, ValueError("tools.0.extensions.echo: refused")), _keep)


async def test_apply_provides_change_maps_a_schema_break_to_the_compose_fault_with_a_value_free_text() -> None:
    with pytest.raises(ManifestComposeError) as exc:
        await apply_provides_change(
            _Pipeline({}),
            _env_spec(),
            _break_schema,
            env={"GUARD_PG_USER": "alice"},
            secret_keys=None,
            env_written=EnvWrite(),
        )

    assert str(exc.value) == "the composed manifest is invalid: mcp.0.title: Field required"
    assert _SECRET not in str(exc.value)


async def test_apply_provides_change_keeps_another_refusal_an_env_refusal() -> None:
    with pytest.raises(InstallEnvError, match=r"^GUARD_PG_USER is not set$"):
        await apply_provides_change(
            _Pipeline({}, ValueError("GUARD_PG_USER is not set")),
            _env_spec(),
            _keep,
            env={"GUARD_PG_USER": "alice"},
            secret_keys=None,
            env_written=EnvWrite(),
        )
