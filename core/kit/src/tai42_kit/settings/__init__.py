"""Settings machinery: the base class, the cache-reset registry, and the owned-prefix audit.

Leaf settings live next to the impl they configure (``tai42_kit.llm``, ``tai42_kit.clients``,
``tai42_kit.logging``).
"""

from tai42_kit.settings.base import TaiBaseSettings
from tai42_kit.settings.cache_registry import (
    StaleHolder,
    keyed_settings_cache,
    register_settings_reset,
    reset_all_settings,
    restamp_settings_born_after,
    settings_birth_mark,
    settings_cache,
    sweep_stale_settings,
)
from tai42_kit.settings.default_namespace import (
    TAI_DEFAULT_ENV_PREFIX,
    DefaultNamespaceMixin,
)
from tai42_kit.settings.env_file import (
    DEFAULT_ENV_FILE,
    env_file_identity,
    env_file_in_effect,
    env_file_reads_suspended,
)
from tai42_kit.settings.env_names import (
    EnvNameIndex,
    SettingsFieldRef,
    settings_field_env_value,
    settings_fields_set_by,
)
from tai42_kit.settings.field_values import (
    ENV_IGNORE_EMPTY,
    KeyMaterial,
    ReloadClass,
    fold_env_name,
    present_env_value,
)
from tai42_kit.settings.judged_env import judged_settings_env, settings_env
from tai42_kit.settings.own import OwnRules, own_model_of, own_over
from tai42_kit.settings.owned_prefix import (
    KUBERNETES_SERVICE_LINK_SUFFIX_RE,
    UnknownOwnedSettingError,
    is_kubernetes_service_link,
    kubernetes_service_link_names,
    owned_env_prefixes,
    refuse_unknown_owned_env,
    unknown_owned_env_keys,
)
from tai42_kit.settings.reader_descriptions import (
    EnvReader,
    EnvReaderField,
    declare_env_reader,
    decode_env_readers,
    describe_env_reader,
    encode_env_readers,
    env_readers,
    on_env_reader_described,
)
from tai42_kit.settings.registration import register_settings_again
from tai42_kit.settings.registrations import (
    SettingsRegistrations,
    restore_settings_registrations,
    settings_registrations,
)
from tai42_kit.settings.registry import (
    SettingsClassInfo,
    SettingsFieldInfo,
    on_settings_registered,
    registered_settings,
)
from tai42_kit.settings.require import (
    NotConfiguredError,
    not_configured_message,
    require,
    require_secret,
    unset_required_settings,
)
from tai42_kit.settings.respawn_class_env import (
    RespawnClassBindings,
    bind_respawn_class_env,
    changes_only_by_respawn,
    respawn_class_bindings,
    respawn_class_env_drift,
    restore_respawn_class_bindings,
    unbind_respawn_class_env,
)
from tai42_kit.settings.string_list import read_string_list
from tai42_kit.settings.value_refusals import SettingValueRefusal, settings_value_refusals

__all__ = [
    "DEFAULT_ENV_FILE",
    "ENV_IGNORE_EMPTY",
    "KUBERNETES_SERVICE_LINK_SUFFIX_RE",
    "TAI_DEFAULT_ENV_PREFIX",
    "DefaultNamespaceMixin",
    "EnvNameIndex",
    "EnvReader",
    "EnvReaderField",
    "KeyMaterial",
    "NotConfiguredError",
    "OwnRules",
    "ReloadClass",
    "RespawnClassBindings",
    "SettingValueRefusal",
    "SettingsClassInfo",
    "SettingsFieldInfo",
    "SettingsFieldRef",
    "SettingsRegistrations",
    "StaleHolder",
    "TaiBaseSettings",
    "UnknownOwnedSettingError",
    "bind_respawn_class_env",
    "changes_only_by_respawn",
    "declare_env_reader",
    "decode_env_readers",
    "describe_env_reader",
    "encode_env_readers",
    "env_file_identity",
    "env_file_in_effect",
    "env_file_reads_suspended",
    "env_readers",
    "fold_env_name",
    "is_kubernetes_service_link",
    "judged_settings_env",
    "keyed_settings_cache",
    "kubernetes_service_link_names",
    "not_configured_message",
    "on_env_reader_described",
    "on_settings_registered",
    "own_model_of",
    "own_over",
    "owned_env_prefixes",
    "present_env_value",
    "read_string_list",
    "refuse_unknown_owned_env",
    "register_settings_again",
    "register_settings_reset",
    "registered_settings",
    "require",
    "require_secret",
    "reset_all_settings",
    "respawn_class_bindings",
    "respawn_class_env_drift",
    "restamp_settings_born_after",
    "restore_respawn_class_bindings",
    "restore_settings_registrations",
    "settings_birth_mark",
    "settings_cache",
    "settings_env",
    "settings_field_env_value",
    "settings_fields_set_by",
    "settings_registrations",
    "settings_value_refusals",
    "sweep_stale_settings",
    "unbind_respawn_class_env",
    "unknown_owned_env_keys",
    "unset_required_settings",
]
