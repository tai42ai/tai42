"""A valid manifest posted whole replaces a stored one that does not read, whatever slip broke it.

The stored manifest is a real file. What the write would read of it stands as an empty document, its
fault goes to the log, and only the posted document's faults reach the caller, at the config service
and at its two doors: the manifest replace and the restore of the backup's manifest section.
"""

from __future__ import annotations

import copy
import logging
from typing import TYPE_CHECKING, Any

import pytest
from ruamel.yaml.error import YAMLError

from tai42_skeleton.app import instance
from tai42_skeleton.backup.sections import _import_manifest
from tai42_skeleton.config.errors import ManifestSchemaError
from tai42_skeleton.config.file_manager import FileConfigManager
from tai42_skeleton.config.secret_seal import ResolvedSecretError
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.config.service.serving_side import ServingSideChecks
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.manifest import runtime as runtime_ops

from .._fakes.bus import FakeBus
from .._fakes.mcp_surface import clean_server
from .._worker_bus import disable_bus
from .fake_pipeline import FakeLiveSurfaceChecks, _service

if TYPE_CHECKING:
    from pathlib import Path

_TYPED = "mcp:\n- title: srv\n  config:\n    url: http://x\n    timeout: !ENV tag:yaml.org,2002:{}\n"
_INDENT_SLIP = "mcp:\n- title: srv\n  config:\n    url: http://x\n   include: [a]\n"

#: Each stored text that does not read, beside a part of its fault.
_UNREAD = {
    "a line indented wrong": (_INDENT_SLIP, "while parsing a block mapping"),
    "a quote not closed": ('mcp:\n- title: "srv\n  config:\n    url: http://x\n', "while scanning a quoted scalar"),
    "a tab for spaces": ("mcp:\n- title: srv\n\tconfig:\n\t  url: http://x\n", "ScannerError"),
    "a key twice": ("mcp: []\nmcp: []\n", 'found duplicate key "mcp"'),
    "a list at the root": ("- title: srv\n  config:\n    url: http://x\n", "Manifest must be a mapping"),
    "a number whose variable is not set": (_TYPED.format("int ${STORED_UNSET}"), "does not take (ValueError)"),
    "a number whose default is a word": (_TYPED.format("int ${STORED_UNSET:abc}"), "does not take (ValueError)"),
    "a yes or no that is neither": (_TYPED.format("bool ${STORED_UNSET:abc}"), "does not take (KeyError)"),
    "a date that is none": (_TYPED.format("timestamp ${STORED_UNSET:abc}"), "does not take (AttributeError)"),
    "a tag nothing reads": ("mcp: !other []\n", "the manifest is not valid YAML at line 1"),
    "bytes that are no text": ("mcp: []\n# \udcff\n", "UnicodeDecodeError"),
}
_unread = pytest.mark.parametrize(("stored", "fault"), list(_UNREAD.values()), ids=list(_UNREAD))


def _manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str, env: str = "") -> FileConfigManager:
    disable_bus(monkeypatch)
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)
    (tmp_path / "manifest.yml").write_text(stored, encoding="utf-8", errors="surrogateescape")
    if env:
        (tmp_path / ".env").write_text(env, encoding="utf-8")
    return FileConfigManager(config_dir_path=str(tmp_path))


def _document(title: str = "srv", **entry: Any) -> dict[str, Any]:
    return {"mcp": [{"title": title, "config": {"url": "http://x"}, **entry}]}


@pytest.mark.parametrize("title", ["srv", "other"])
@_unread
async def test_a_valid_document_replaces_a_file_that_does_not_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stored: str,
    fault: str,
    title: str,
) -> None:
    manager = _manager(tmp_path, monkeypatch, stored)
    service, admin, _bus = _service(manager)

    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.config.service.resolution"):
        await service.apply_replace(_document(title))

    assert manager.read_manifest() == _document(title)
    assert admin.calls == 1
    (record,) = caplog.records
    assert "the stored manifest does not read" in record.getMessage()
    assert fault in caplog.text


@pytest.mark.parametrize("title", ["srv", "other"])
async def test_a_valid_document_replaces_a_file_with_a_wrong_field_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    manager = _manager(tmp_path, monkeypatch, "mcp:\n- title: srv\n  config:\n    adress: http://x\n")
    service, _admin, _bus = _service(manager)

    await service.apply_replace(_document(title))

    assert manager.read_manifest() == _document(title)


@_unread
async def test_only_the_posted_document_s_faults_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str, fault: str
) -> None:
    manager = _manager(tmp_path, monkeypatch, stored)
    before = (tmp_path / "manifest.yml").read_bytes()
    service, _admin, _bus = _service(manager)

    with pytest.raises(ManifestSchemaError, match=r"^unknown field connectorz$"):
        await service.apply_replace({**_document(), "connectorz": []})

    assert (tmp_path / "manifest.yml").read_bytes() == before


@pytest.mark.parametrize("name", ["a line indented wrong", "a number whose default is a word"])
async def test_a_change_of_a_file_that_does_not_read_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    stored, fault = _UNREAD[name]
    manager = _manager(tmp_path, monkeypatch, stored)
    service, _admin, _bus = _service(manager)

    with pytest.raises((YAMLError, ValueError)) as caught:
        await service.apply_change(lambda document: document.update(user_tools=[]))

    assert fault in str(caught.value)
    assert (tmp_path / "manifest.yml").read_text() == stored


async def test_a_store_that_cannot_be_read_is_not_taken_for_a_broken_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path, monkeypatch, "mcp: []\n")
    service, admin, _bus = _service(manager)

    def refuse() -> dict[str, Any]:
        raise PermissionError("the store does not answer")

    monkeypatch.setattr(manager, "read_manifest_preserved", refuse)
    with pytest.raises(PermissionError, match="the store does not answer"):
        await service.apply_replace(_document())

    assert (tmp_path / "manifest.yml").read_text() == "mcp: []\n"
    assert admin.calls == 0


# -- what the write judges against the stored document ------------------------------------------


@pytest.mark.usefixtures(clean_server.__name__)
async def test_the_running_server_does_not_hold_its_own_title_against_the_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path, monkeypatch, _INDENT_SLIP)
    app = instance.app
    async with app.app_context(Manifest.model_validate({})):

        def send(text: str) -> str:
            """Send ``text``."""
            return text

        app._tool_binding.bind_tool_func(owner="srv", name="srv__send")(send)
        assert app._tool_binding.name_holder("srv__send") == "the manifest entry srv"
        service, _admin, _bus = _service(manager, live_surface_checks=ServingSideChecks(app))

        await service.apply_replace(_document())

    assert manager.read_manifest() == _document()


async def test_a_title_another_holds_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path, monkeypatch, _INDENT_SLIP)
    service, _admin, _bus = _service(manager, live_surface_checks=FakeLiveSurfaceChecks(holders={"srv": "preset srv"}))

    with pytest.raises(ConflictError, match=r"^srv is taken by preset srv$"):
        await service.apply_replace(_document())


async def test_a_file_that_does_not_read_picks_no_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path, monkeypatch, _INDENT_SLIP)
    service, admin, _bus = _service(manager)
    document = _document(include=["srv__send"])

    await service.apply_replace(copy.deepcopy(document))

    assert manager.read_manifest() == document
    assert admin.listed == []


@_unread
async def test_a_value_marked_secret_is_refused_in_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str, fault: str
) -> None:
    env = "TOKEN=a-secret-token-value\nTAI_ENV_SECRET_KEYS=TOKEN\n"
    manager = _manager(tmp_path, monkeypatch, stored, env)
    before = (tmp_path / "manifest.yml").read_bytes()
    service, _admin, _bus = _service(manager)
    document = _document()
    document["mcp"][0]["config"]["headers"] = {"Authorization": "Bearer a-secret-token-value"}

    with pytest.raises(ResolvedSecretError) as caught:
        await service.apply_replace(document)

    assert str(caught.value) == (
        "mcp[0].config.headers.Authorization would store in plain text the value of TOKEN; "
        "write the variable there as an !ENV marker"
    )
    assert (tmp_path / "manifest.yml").read_bytes() == before


# -- the two doors ------------------------------------------------------------------------------


def _serve_from_app(monkeypatch: pytest.MonkeyPatch, manager: FileConfigManager) -> None:
    """Hand both doors a config service over ``manager``, on the process app's bus."""
    bus = FakeBus(origin="serve-test")
    monkeypatch.setattr(instance.app, "_bus", bus)
    service, _admin, _bus = _service(manager, bus=bus)
    monkeypatch.setattr(ConfigService, "from_app", classmethod(lambda cls: service))


@_unread
async def test_the_manifest_replace_answers_with_the_posted_document_s_fault_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str, fault: str
) -> None:
    manager = _manager(tmp_path, monkeypatch, stored)
    _serve_from_app(monkeypatch, manager)

    with pytest.raises(BadRequestError) as caught:
        await runtime_ops.update_manifest("connectorz: []\n")
    assert str(caught.value) == "invalid manifest: unknown field connectorz"

    await runtime_ops.update_manifest("mcp:\n- title: srv\n  config:\n    url: http://x\n")
    assert manager.read_manifest() == _document()


@_unread
async def test_the_backup_restore_answers_with_the_restored_document_s_fault_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str, fault: str
) -> None:
    manager = _manager(tmp_path, monkeypatch, stored)
    _serve_from_app(monkeypatch, manager)

    with pytest.raises(ManifestSchemaError, match=r"^unknown field connectorz$"):
        await _import_manifest({"connectorz": []})

    report = await _import_manifest(_document())
    assert (report.updated, report.errors) == (1, [])
    assert manager.read_manifest() == _document()
