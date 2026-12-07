"""BackendSettings defaults + the cached accessor."""

from __future__ import annotations

import json
import subprocess
import sys

from tai42_skeleton.backend.settings import BackendSettings, base_backend_settings


def test_backend_settings_defaults() -> None:
    settings = BackendSettings()
    assert settings.manifest_key == "MANIFEST_KEY"
    assert settings.task_timeout == 300
    assert settings.tool_name_arg == "backend_tool_name"


def test_base_backend_settings_is_cached() -> None:
    base_backend_settings.cache_clear()
    try:
        first = base_backend_settings()
        assert isinstance(first, BackendSettings)
        # The accessor is memoized: same instance on the next call.
        assert base_backend_settings() is first
    finally:
        base_backend_settings.cache_clear()


def test_the_dispatch_fields_are_inherited_from_the_shared_dispatch_group() -> None:
    """The host's dispatch fields are INHERITED from the group every backend plugin shares,
    so the two sides of tool dispatch meet on the same names, defaults and reload classes by
    construction — the env surface under ``BACKEND_`` is unchanged."""
    from tai42_kit.backend import BackendDispatchSettings

    assert issubclass(BackendSettings, BackendDispatchSettings)
    assert BackendSettings.model_config.get("env_prefix") == "BACKEND_"
    assert set(BackendSettings.model_fields) == {"manifest_key", "task_timeout", "tool_name_arg"}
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
