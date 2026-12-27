"""BackendSettings defaults + the cached accessor."""

from __future__ import annotations

import json
import subprocess
import sys

from tai42_skeleton.backend.settings import BackendSettings, base_backend_settings


def test_backend_settings_defaults() -> None:
    settings = BackendSettings()
    assert settings.manifest_key == "MANIFEST_KEY"


def test_base_backend_settings_is_cached() -> None:
    base_backend_settings.cache_clear()
    try:
        first = base_backend_settings()
        assert isinstance(first, BackendSettings)
        # The accessor is memoized: same instance on the next call.
        assert base_backend_settings() is first
    finally:
        base_backend_settings.cache_clear()


def test_the_host_holds_the_manifest_key_alone_as_every_backend_declares_it() -> None:
    """The manifest key is INHERITED from the group every backend plugin's settings extend, so
    the host and a backend meet on its name, default and reload class by construction; the job
    limit and the tool-name argument, which the host never reads, are no settings of its own."""
    from tai42_kit.backend import BackendDispatchSettings

    assert BackendSettings.model_config.get("env_prefix") == "BACKEND_"
    assert set(BackendSettings.model_fields) == {"manifest_key"}
    host, backend = BackendSettings.model_fields["manifest_key"], BackendDispatchSettings.model_fields["manifest_key"]
    assert (host.default, host.json_schema_extra) == (backend.default, backend.json_schema_extra)
    assert "manifest_key" not in vars(BackendSettings).get("__annotations__", {})


def test_the_serving_app_registers_the_backend_settings_group() -> None:
    """The serve worker reports and audits the backend's ``BACKEND_*`` settings, though only a
    backend process reads them: importing the serving app registers the group, with no ``tai``
    command module loaded."""
    probe = (
        "import json, sys\n"
        "from tai42_skeleton.app import instance\n"
        "from tai42_skeleton.app.route_registry import load_api_routes\n"
        "from tai42_kit.settings import registered_settings\n"
        "load_api_routes()\n"
        "print(json.dumps({\n"
        "    'groups': [g.name for g in registered_settings()],\n"
        "    'cli': sorted(m for m in sys.modules if m.startswith('tai42_skeleton.cli')),\n"
        "}))\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    report = json.loads(result.stdout.strip().splitlines()[-1])

    assert report["cli"] == []
    assert "BackendSettings" in report["groups"]
