"""A changed broker, result backend or RedBeat address reaches no built Celery app.

A worker and a beat run on the app their process built at boot, while a reload's reads and sends
use the new address; a process left on the old one never meets them, so each address is
``recycle`` class and a change respawns the process.
"""

from __future__ import annotations

import pytest
from tai42_kit.settings import registered_settings, reset_all_settings

from tai42_backend_celery.core.app import create_celery_app
from tai42_backend_celery.core.settings import celery_settings


@pytest.mark.parametrize(
    ("env_var", "conf_key", "group_name", "field_name"),
    [
        ("CELERY_BROKER_URL", "broker_url", "CelerySettings", "broker_url"),
        ("CELERY_RESULT_BACKEND", "result_backend", "CelerySettings", "result_backend"),
        ("CELERY_REDBEAT_REDIS_URL", "redbeat_redis_url", "CeleryRedbeatRedisSettings", "redis_url"),
    ],
)
def test_a_changed_address_reaches_a_running_process_by_a_respawn_alone(
    monkeypatch: pytest.MonkeyPatch, env_var: str, conf_key: str, group_name: str, field_name: str
) -> None:
    with monkeypatch.context() as env:
        env.setenv(env_var, "redis://booted:6391/4")
        reset_all_settings()
        app = create_celery_app()
        env.setenv(env_var, "redis://changed:6392/5")
        reset_all_settings()

        settings = celery_settings()
        read = getattr(settings.redbeat if group_name == "CeleryRedbeatRedisSettings" else settings, field_name)
        assert read == "redis://changed:6392/5"
        assert app.conf[conf_key] == "redis://booted:6391/4"
    reset_all_settings()

    [group] = [info for info in registered_settings() if info.name == group_name]
    assert {field.name: field.reload_class for field in group.fields}[field_name] == "recycle"
