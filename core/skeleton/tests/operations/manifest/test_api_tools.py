"""Op-level oracles for ``update_api_tools`` (the api_tools include/exclude list edit).

The edit merges add/remove over the stored lists order-stably; an add already present is
a 400, a remove absent a 404, and an include/exclude overlap or a name no operation face
carries, both of which the pipeline rejects, is a 400 from inside the transaction.
``update_api_tools`` is authority-changing (tier-2).
"""

from __future__ import annotations

import pytest

from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError
from tai42_skeleton.operations.manifest import api_tools as api_tools_ops
from tai42_skeleton.operations.manifest import sections as section_ops
from tai42_skeleton.operations.projection import is_tier2

from .conftest import _install_mutate_pipeline, _MutateStore, _ReloadAdmin


async def test_update_api_tools_all_four_empty_400(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MutateStore(manifest={})
    admin = _ReloadAdmin()
    bus = _install_mutate_pipeline(monkeypatch, store=store, admin=admin)

    with pytest.raises(BadRequestError, match="nothing to change"):
        await api_tools_ops.update_api_tools()

    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


async def test_update_api_tools_add_and_remove_both_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MutateStore(manifest={"api_tools": {"include": ["list_agents"], "exclude": ["list_doors"]}})
    _install_mutate_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

    await api_tools_ops.update_api_tools(
        include_add=["list_channels"], exclude_add=["list_hooks"], exclude_remove=["list_doors"]
    )

    assert store.manifest["api_tools"]["include"] == ["list_agents", "list_channels"]
    assert store.manifest["api_tools"]["exclude"] == ["list_hooks"]


async def test_update_api_tools_creates_mapping_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MutateStore(manifest={})
    _install_mutate_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

    await api_tools_ops.update_api_tools(include_add=["list_members"])

    assert store.manifest["api_tools"]["include"] == ["list_members"]


async def test_update_api_tools_add_already_present_400(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MutateStore(manifest={"api_tools": {"include": ["list_members"]}})
    _install_mutate_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

    with pytest.raises(BadRequestError, match="list_members"):
        await api_tools_ops.update_api_tools(include_add=["list_members"])

    assert store.persisted == []


async def test_update_api_tools_duplicate_name_within_add_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # A name repeated WITHIN one add list is a malformed request: refuse it loudly rather than
    # append it twice (the include/exclude list would then carry the name duplicated).
    store = _MutateStore(manifest={"api_tools": {"include": ["list_agents"]}})
    _install_mutate_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

    with pytest.raises(BadRequestError, match="list_extensions"):
        await api_tools_ops.update_api_tools(include_add=["list_extensions", "list_extensions"])

    assert store.persisted == []


async def test_update_api_tools_remove_absent_404(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MutateStore(manifest={"api_tools": {"include": ["list_members"]}})
    _install_mutate_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

    with pytest.raises(NotFoundError, match="op_ghost"):
        await api_tools_ops.update_api_tools(include_remove=["op_ghost"])

    assert store.persisted == []


async def test_update_api_tools_overlap_after_edit_pipeline_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # Adding a name to ``include`` that already sits in ``exclude`` produces an
    # include/exclude overlap the pipeline's ApiToolsConfig validator rejects — a 400
    # from inside the transaction, nothing persisted.
    store = _MutateStore(manifest={"api_tools": {"include": [], "exclude": ["list_hook_runs"]}})
    _install_mutate_pipeline(monkeypatch, store=store, admin=_ReloadAdmin())

    with pytest.raises(BadRequestError, match="invalid api_tools config"):
        await api_tools_ops.update_api_tools(include_add=["list_hook_runs"])

    assert store.persisted == []


@pytest.mark.parametrize("curation", ["include", "exclude"])
async def test_update_api_tools_naming_no_face_400_before_anything_persists(
    monkeypatch: pytest.MonkeyPatch, curation: str
) -> None:
    store = _MutateStore(manifest={})
    admin = _ReloadAdmin()
    bus = _install_mutate_pipeline(monkeypatch, store=store, admin=admin)

    with pytest.raises(BadRequestError) as caught:
        await api_tools_ops.update_api_tools(**{f"{curation}_add": ["ghost"]})

    assert str(caught.value).startswith(
        f"invalid api_tools config: api_tools.{curation}.0: no operation face has this name; "
        "the operations' faces are ["
    )
    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


def test_update_api_tools_is_authority_changing_tier2() -> None:
    meta = operation_metadata_of(api_tools_ops.update_api_tools)
    assert meta.authority_changing is True
    assert is_tier2(meta) is True
    # The per-entry add/remove ops stay module-selection (tier-0), like set_mcp_config.
    assert is_tier2(operation_metadata_of(section_ops.add_mcp_entries)) is False
