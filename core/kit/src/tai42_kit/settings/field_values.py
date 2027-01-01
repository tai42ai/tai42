"""What a settings field declares of its value, and how the settings layer reads that value from an env."""

from collections.abc import Mapping
from typing import Annotated, Final, Literal

from pydantic import Field, SecretStr

# Reload disposition of a settings group (or a single field) across a settings
# epoch flip: ``hot`` re-reads live, ``recycle`` needs its pooled resource torn
# down and rebuilt, ``excluded`` must not change without a full process restart.
ReloadClass = Literal["hot", "recycle", "excluded"]

# Field type for env-sourced key material (KEKs, HMAC/signing keys). A
# ``SecretStr`` so masking applies everywhere a secret does; the ``key_material``
# flag is what the registry surfaces so downstream policy can refuse to expose it.
KeyMaterial = Annotated[SecretStr, Field(json_schema_extra={"key_material": True})]

# The settings layer reads an empty env value as absent (``env_ignore_empty``).
ENV_IGNORE_EMPTY: Final = True


def fold_env_name(name: str) -> str:
    """``name`` as the settings layer matches env names: upper-cased.

    A settings group reads env names case-insensitively (pydantic-settings' default), so
    ``app_args_port`` and ``APP_ARGS_PORT`` set the same field; the registry records each name
    upper-cased. A test of an env name against a set of settings names folds both sides here.
    """
    return name.upper()


def present_env_value(env: Mapping[str, str], var: str) -> str | None:
    """The value the settings layer reads for ``var``; ``None`` when absent or empty.

    Every spelling of ``var`` in ``env`` counts (:func:`fold_env_name`): an empty one is absent
    (the kit's empty-is-absent rule) and of the others the last one wins, as the settings
    layer's env source reads them.
    """
    folded = fold_env_name(var)
    value: str | None = None
    for key, candidate in env.items():
        if fold_env_name(key) == folded and not (ENV_IGNORE_EMPTY and candidate == ""):
            value = candidate
    return value
