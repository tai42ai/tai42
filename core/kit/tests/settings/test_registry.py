"""Settings registry: every concrete ``TaiBaseSettings`` subclass self-registers
as a plain-data group. Extraction honors aliases, marks secrets, emits each
default in its JSON form (none for a default without one), and references
nested settings as their own group."""

import dataclasses
import enum
import json
import re
import sys
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, NamedTuple, TypedDict, cast

import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    Json,
    JsonValue,
    SecretStr,
    StringConstraints,
)
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, SettingsConfigDict
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolKwargsOf

from tai42_kit.clients.settings import RedisConnectionSettings
from tai42_kit.settings import (
    KeyMaterial,
    ReloadClass,
    SettingsClassInfo,
    SettingsFieldInfo,
    TaiBaseSettings,
    bind_respawn_class_env,
    changes_only_by_respawn,
    on_settings_registered,
    register_settings_again,
    registered_settings,
    registry,
    respawn_class_bindings,
    respawn_class_env,
    respawn_class_env_drift,
    restore_respawn_class_bindings,
    restore_settings_registrations,
    settings_field_env_value,
    settings_registrations,
    unbind_respawn_class_env,
)
from tai42_kit.settings.registry import (
    _factory_needs_validated_data,
    _register,
    _resolve_default,
    registered_only,
    registrations_kept,
)

from ..registered_groups import registered_group  # noqa: TID252 shared across the suite's packages


@pytest.fixture(autouse=True)
def _clean_registry():
    """Run every test on an empty registry, then restore the registrations it replaced.

    Locally-defined classes never leak into or out of a test, and the groups the
    imported modules registered are back in place for whatever runs next.
    """
    with registered_only():
        yield


def _field(group_name: str, field_name: str):
    for f in registered_group(group_name).fields:
        if f.name == field_name:
            return f
    raise AssertionError(f"field {field_name!r} not on group {group_name!r}")


def test_subclass_appears_with_extracted_fields():
    class WidgetSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="WIDGET_")

        host: str = "localhost"
        port: int = 8080

    host = _field("WidgetSettings", "host")
    assert host.env_var == "WIDGET_HOST"
    assert host.type == "string"
    assert host.required is False
    assert host.secret is False
    assert host.default == "localhost"

    port = _field("WidgetSettings", "port")
    assert port.env_var == "WIDGET_PORT"
    assert port.type == "integer"
    assert port.default == 8080


def test_required_field_has_no_default():
    class NeedsSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NEEDS_")

        token: str

    token = _field("NeedsSettings", "token")
    assert token.required is True
    assert token.default is None


def test_optional_field_reports_underlying_type():
    class MaybeSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="MAYBE_")

        count: int | None = None

    count = _field("MaybeSettings", "count")
    assert count.type == "integer"  # null-union resolves to the underlying type
    assert count.default is None


def test_validation_alias_overrides_prefixed_env_var():
    class AliasSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="TAI_MCP_")

        manifest_path: str = Field(default="/m", validation_alias="TAI_MANIFEST_PATH")

    field = _field("AliasSettings", "manifest_path")
    assert field.env_var == "TAI_MANIFEST_PATH"  # alias wins over prefix formula


def test_secretstr_field_is_secret_and_hides_default():
    class SecretSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="SECRET_")

        api_key: SecretStr = SecretStr("baked-in")

    field = _field("SecretSettings", "api_key")
    assert field.secret is True
    assert field.default is None  # a secret default is never emitted


class _KeyedEntry(BaseModel):
    label: str = ""
    key: SecretStr | None = None


class _FlaggedEntry(BaseModel):
    token: str = Field(default="", json_schema_extra={"secret": True})


@pytest.mark.parametrize(
    "annotation",
    [
        list[SecretStr],
        dict[str, SecretStr],
        dict[str, SecretStr] | None,
        _KeyedEntry,
        list[_KeyedEntry],
        list[_FlaggedEntry],
    ],
)
def test_a_secret_anywhere_in_a_field_s_type_marks_it_secret_and_hides_its_default(annotation):
    class HeldSecretSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="HELDSECRET_")
        held: annotation = cast(Any, None)  # pyright: ignore[reportInvalidTypeForm]
        plain: list[str] = Field(default_factory=list)

    held = _field("HeldSecretSettings", "held")
    assert held.secret is True
    assert held.default is None
    assert _field("HeldSecretSettings", "plain").secret is False


def test_json_schema_extra_marks_secret():
    class FlaggedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="FLAGGED_")

        token: str = Field(default="t", json_schema_extra={"secret": True})

    field = _field("FlaggedSettings", "token")
    assert field.secret is True
    assert field.default is None


def test_registry_exclude_base_does_not_appear():
    from typing import ClassVar

    class AbstractBase(TaiBaseSettings):
        registry_exclude: ClassVar[bool] = True

        shared: str = "x"

    assert all(info.name != "AbstractBase" for info in registered_settings())


def test_concrete_subclass_of_excluded_base_registers():
    # Own-attribute exclude, not inherited: a concrete subclass of an excluded
    # connection-settings base still registers as its own group.
    class AppRedisSettings(RedisConnectionSettings):
        model_config = SettingsConfigDict(env_prefix="APP_REDIS_")

    group = registered_group("AppRedisSettings")
    redis_url = _field("AppRedisSettings", "redis_url")
    assert redis_url.env_var == "APP_REDIS_REDIS_URL"
    assert any(f.name == "decode_responses" for f in group.fields)


def test_nested_settings_field_references_own_group_once():
    class ChildSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="CHILD_")

        flag: bool = True

    class ParentSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PARENT_")

        child: ChildSettings = ChildSettings()
        label: str = "p"

    # The sub-model appears as its own group exactly once — no duplicate.
    child_groups = [info for info in registered_settings() if info.name == "ChildSettings"]
    assert len(child_groups) == 1

    # The parent's field is a non-editable reference to that group.
    child_field = _field("ParentSettings", "child")
    assert child_field.nested_group == "ChildSettings"
    assert child_field.env_var == ""
    assert child_field.type == "object"
    assert child_field.required is False
    assert child_field.default is None
    assert child_field.secret is False


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Priority(enum.IntEnum):
    LOW = 1
    HIGH = 2


def test_optional_enum_reports_underlying_scalar_type():
    class OptEnumSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="OPTENUM_")

        opt_enum: Color | None = None
        opt_int_enum: Priority | None = None

    opt = _field("OptEnumSettings", "opt_enum")
    assert opt.type == "string"  # str-Enum $ref resolved to its underlying scalar
    opt_int = _field("OptEnumSettings", "opt_int_enum")
    assert opt_int.type == "integer"  # IntEnum $ref resolved to its underlying scalar


def test_plain_enum_reports_underlying_scalar_type():
    class PlainEnumSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PLAINENUM_")

        plain_enum: Color = Color.RED

    field = _field("PlainEnumSettings", "plain_enum")
    assert field.type == "string"


def test_plain_int_enum_reports_integer_type():
    class PlainIntEnumSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PLAININTENUM_")

        plain_int_enum: Priority = Priority.LOW

    field = _field("PlainIntEnumSettings", "plain_int_enum")
    assert field.type == "integer"  # non-optional IntEnum resolves to its underlying scalar


def test_enum_default_uses_value():
    class EnumDefaultSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="ENUMDEF_")

        plain_enum: Color = Color.RED

    field = _field("EnumDefaultSettings", "plain_enum")
    assert field.default == "red"  # the JSON-safe ``.value``, not None


def test_alias_choices_reports_first_choice_as_env_var():
    class ChoiceSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PROBE_")

        probe: str = Field(default="x", validation_alias=AliasChoices("A_ONE", "A_TWO"))

    field = _field("ChoiceSettings", "probe")
    # pydantic-settings ignores env_prefix once a validation_alias is set; the
    # primary env var is the first choice, not the prefix formula.
    assert field.env_var == "A_ONE"


@pytest.mark.parametrize("option", ["populate_by_name", "validate_by_name"])
def test_a_field_also_read_by_its_own_name_lists_that_name_after_its_aliases(monkeypatch, option):
    class ByNameSettings(TaiBaseSettings):
        model_config = cast(SettingsConfigDict, {"env_prefix": "BYNAME_", option: True})
        port: int = Field(default=1, validation_alias=AliasChoices("BYNAME_LISTEN", "ELSEWHERE_PORT"))

    assert _field("ByNameSettings", "port").accepted_env_vars == ["BYNAME_LISTEN", "ELSEWHERE_PORT", "BYNAME_PORT"]
    monkeypatch.setenv("BYNAME_PORT", "7")
    assert ByNameSettings().model_dump()["port"] == 7


def test_an_aliased_nested_group_lists_the_names_its_alias_declares(monkeypatch):
    class AliasedInnerSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="ALIASEDINNER_")
        url: str = ""

    class AliasedOuterSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="ALIASEDOUTER_")
        inner: AliasedInnerSettings = Field(
            default_factory=AliasedInnerSettings, validation_alias=AliasChoices("ALIASED_A", "ALIASED_B")
        )

    assert _field("AliasedOuterSettings", "inner").accepted_env_vars == ["ALIASED_A", "ALIASED_B"]
    monkeypatch.setenv("ALIASEDOUTER_INNER", json.dumps({"url": "unread"}))
    assert AliasedOuterSettings().inner.url == ""
    monkeypatch.setenv("ALIASED_B", json.dumps({"url": "read"}))
    assert AliasedOuterSettings().inner.url == "read"


def test_alias_choices_with_no_string_choice_raises():
    # An AliasChoices whose every choice is a path (list) alias has no plain
    # string env var to report; extraction must raise rather than guess one.
    with pytest.raises(ValueError, match="no string choice"):

        class PathAliasSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="PATHALIAS_")

            probe: str = Field(default="x", validation_alias=AliasChoices(AliasPath("nested", "key")))


def test_case_sensitive_env_var_is_not_upper_cased():
    class CaseSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="probe_", case_sensitive=True)

        Endpoint: str = "x"

    field = _field("CaseSettings", "Endpoint")
    assert field.env_var == "probe_Endpoint"  # declared casing preserved


def test_validated_data_default_factory_registers_without_crashing():
    def _factory(data):  # pydantic 2.10+ validated-data factory (1-arg)
        return data["missing"]

    class FactorySettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="FACTORY_")

        value: str = Field(default_factory=_factory)

    # Registration must not crash even though the factory raises when invoked
    # with no validated data; the display default is simply absent.
    field = _field("FactorySettings", "value")
    assert field.default is None


def test_zero_arg_default_factory_error_propagates():
    def _broken_factory():  # plain 0-arg factory with a genuine bug
        raise RuntimeError("factory is broken")

    # A 0-arg factory is evaluated at registration; a real error inside it must
    # surface loudly, never be hidden behind a ``None`` display default.
    with pytest.raises(RuntimeError, match="factory is broken"):

        class BrokenFactorySettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="BROKENFACTORY_")

            value: str = Field(default_factory=_broken_factory)


def test_list_builtin_default_factory_reports_empty_list():
    class ListFactorySettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="LISTFACTORY_")

        tags: list[str] = Field(default_factory=list)

    # ``list`` is a builtin whose signature cannot be introspected; it is the
    # plain no-arg factory pydantic calls, so its default is an empty list — not
    # silently absent as if it needed validated data.
    field = _field("ListFactorySettings", "tags")
    assert field.default == []


def test_dict_builtin_default_factory_reports_empty_dict():
    class DictFactorySettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="DICTFACTORY_")

        meta: dict[str, str] = Field(default_factory=dict)

    field = _field("DictFactorySettings", "meta")
    assert field.default == {}


def test_set_builtin_default_factory_is_called_and_yields_empty_set():
    # ``set`` is a builtin (uninspectable signature): it does NOT need validated
    # data, so it is called and returns an empty set rather than being skipped.
    # (This asserts the resolved value; the emitted field default is its list form.)
    assert _factory_needs_validated_data(set) is False
    assert _resolve_default(FieldInfo(default_factory=set)) == set()


def test_single_defaulted_positional_factory_is_called():
    def _factory(data=None):  # one positional param WITH a default: plain 0-required-arg
        return "resolved"

    class DefaultedPosSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="DEFAULTEDPOS_")

        value: str = Field(default_factory=_factory)

    # A lone positional parameter that carries a default is genuinely callable
    # with no args (pydantic calls it), so its real value is reported, not None.
    field = _field("DefaultedPosSettings", "value")
    assert field.default == "resolved"


def test_reregistration_replaces_not_duplicates():
    class ReloadSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RELOAD_")

        value: int = 1

    before = len(registered_settings())
    # Simulate a module re-import re-running the hook with the same qualname.
    _register(ReloadSettings)
    _register(ReloadSettings)
    after = len(registered_settings())
    assert after == before  # keyed by qualname — replaced, never accumulated


def test_non_json_safe_default_is_emitted_as_none():
    class BinaryDefaultSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BINARY_")

        blob: bytes = b"seed"

    # A non-secret default with no JSON representation (bytes) cannot go on the
    # wire for the settings-schema, so extraction emits None rather than the raw
    # value.
    field = _field("BinaryDefaultSettings", "blob")
    assert field.default is None


def test_path_duration_and_set_defaults_are_emitted_in_their_env_form(monkeypatch: pytest.MonkeyPatch):
    class TypedDefaultSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="TYPED_")

        state_path: Path = Path("/srv/state")
        session_ttl: timedelta = timedelta(days=180)
        mime_allowlist: frozenset[str] = frozenset({"text/plain", "image/png", "application/pdf"})

    # A path is emitted as its string, a duration as its ISO 8601 form, and a set as
    # a sorted list, so the emitted value is stable across processes.
    assert _field("TypedDefaultSettings", "state_path").default == "/srv/state"
    assert _field("TypedDefaultSettings", "session_ttl").default == "P180D"
    assert _field("TypedDefaultSettings", "mime_allowlist").default == ["application/pdf", "image/png", "text/plain"]

    # Each emitted form is one the field reads back from the environment as the
    # same default (a scalar as the raw value, a collection as JSON).
    defaults = TypedDefaultSettings()
    for info in registered_group("TypedDefaultSettings").fields:
        value = info.default
        monkeypatch.setenv(info.env_var, value if isinstance(value, str) else json.dumps(value))
    assert TypedDefaultSettings() == defaults


def test_fieldless_subclass_is_not_registered():
    class MarkerSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="MARKER_")

    # No fields means nothing env-configurable, so the empty-model_fields guard
    # skips the class — it never appears as a group.
    assert all(info.name != "MarkerSettings" for info in registered_settings())


def test_reload_class_defaults_to_hot():
    class HotSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="HOT_")

        value: int = 1

    group = registered_group("HotSettings")
    assert group.reload_class == "hot"  # kit default when nothing is declared
    assert _field("HotSettings", "value").reload_class == "hot"


def test_reload_class_class_var_declares_group_and_fields():
    class RecycleSettings(TaiBaseSettings):
        reload_class: ClassVar[ReloadClass] = "recycle"
        model_config = SettingsConfigDict(env_prefix="RECYCLE_")

        value: int = 1

    group = registered_group("RecycleSettings")
    assert group.reload_class == "recycle"
    # A field with no override takes its class's disposition.
    assert _field("RecycleSettings", "value").reload_class == "recycle"


def test_reload_class_is_inherited_by_subclass():
    class RecycleBase(TaiBaseSettings):
        reload_class: ClassVar[ReloadClass] = "recycle"
        registry_exclude: ClassVar[bool] = True

    class ChildRecycleSettings(RecycleBase):
        model_config = SettingsConfigDict(env_prefix="CHILDRECYCLE_")

        value: int = 1

    # Inheriting getattr semantics: the subclass carries the base's declaration
    # even though it never restates it (unlike the own-attribute registry_exclude).
    group = registered_group("ChildRecycleSettings")
    assert group.reload_class == "recycle"
    assert _field("ChildRecycleSettings", "value").reload_class == "recycle"


def test_reload_field_override_wins_over_class():
    class MixedReloadSettings(TaiBaseSettings):
        reload_class: ClassVar[ReloadClass] = "recycle"
        model_config = SettingsConfigDict(env_prefix="MIXEDRELOAD_")

        rebuilt: int = 1
        pinned: int = Field(default=2, json_schema_extra={"reload": "excluded"})

    # The per-field override wins; sibling fields keep the class disposition.
    assert _field("MixedReloadSettings", "rebuilt").reload_class == "recycle"
    assert _field("MixedReloadSettings", "pinned").reload_class == "excluded"
    # The group-level value is unaffected by a field override.
    assert registered_group("MixedReloadSettings").reload_class == "recycle"


def test_nested_group_reference_inherits_class_reload_class():
    class NestedChildSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NESTEDCHILD_")

        flag: bool = True

    class RecycleParentSettings(TaiBaseSettings):
        reload_class: ClassVar[ReloadClass] = "recycle"
        model_config = SettingsConfigDict(env_prefix="RECYCLEPARENT_")

        child: NestedChildSettings = NestedChildSettings()

    # A nested-group reference inherits its owning class's disposition, exactly
    # like a sibling scalar field would — not the "hot" default.
    child_field = _field("RecycleParentSettings", "child")
    assert child_field.nested_group == "NestedChildSettings"
    assert child_field.reload_class == "recycle"
    assert child_field.key_material is False  # a group reference is not key material


def test_a_field_a_thing_may_own_names_the_thing():
    class OwnedChildSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="OWNEDCHILD_")

        flag: bool = True

    class OwnedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="OWNED_")

        marked: int = Field(default=1, json_schema_extra={"own_of": "widget"})
        plain: int = 2
        marked_group: OwnedChildSettings = Field(
            default_factory=OwnedChildSettings, json_schema_extra={"own_of": "widget"}
        )
        plain_group: OwnedChildSettings = OwnedChildSettings()

    assert _field("OwnedSettings", "marked").own_of == "widget"
    assert _field("OwnedSettings", "plain").own_of is None
    assert _field("OwnedSettings", "marked_group").own_of == "widget"
    assert _field("OwnedSettings", "plain_group").own_of is None


def test_invalid_reload_override_raises():
    # A non-``ReloadClass`` override surfaces loudly at registration, never a
    # silent coercion to a default.
    with pytest.raises(ValueError, match="reload class"):

        class BadReloadSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="BADRELOAD_")

            value: int = Field(default=1, json_schema_extra={"reload": "warm"})


def test_key_material_field_is_flagged_and_secret():
    class CryptoSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="CRYPTO_")

        kek: KeyMaterial
        note: str = "n"

    kek = _field("CryptoSettings", "kek")
    assert kek.key_material is True
    assert kek.secret is True  # KeyMaterial is a SecretStr, so masking still applies
    assert kek.default is None

    note = _field("CryptoSettings", "note")
    assert note.key_material is False  # plain fields are not key material


def test_key_material_masks_a_baked_in_default():
    class SeededCryptoSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="SEEDEDCRYPTO_")

        kek: KeyMaterial = SecretStr("baked-in")

    kek = _field("SeededCryptoSettings", "kek")
    assert kek.key_material is True
    assert kek.secret is True
    assert kek.default is None  # a secret default is never emitted on the wire


def test_optional_key_material_keeps_both_flags():
    class OptionalCryptoSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="OPTIONALCRYPTO_")

        kek: KeyMaterial | None = None

    kek = _field("OptionalCryptoSettings", "kek")
    # The flags live on Annotated metadata nested inside the Optional; extraction
    # hoists them so a nullable key-material field is not silently unmasked.
    assert kek.key_material is True
    assert kek.secret is True
    assert kek.default is None  # masked to None like any secret field
    assert kek.type == "string"  # the null-union resolves to the SecretStr scalar


def test_optional_secretstr_stays_secret():
    class OptionalSecretSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="OPTIONALSECRET_")

        api_key: SecretStr | None = None

    field = _field("OptionalSecretSettings", "api_key")
    # A plain ``SecretStr | None`` is detected via the annotation subclass check;
    # unwrapping Annotated must not regress this path.
    assert field.secret is True
    assert field.key_material is False
    assert field.default is None


def test_a_templated_text_field_is_marked_and_a_plain_field_is_not():
    class PromptedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PROMPTED_")

        prompt: TemplatedText | None = None
        required_prompt: TemplatedText
        note: str = "n"

    assert _field("PromptedSettings", "prompt").names_stored_refs is True
    assert _field("PromptedSettings", "required_prompt").names_stored_refs is True
    assert _field("PromptedSettings", "note").names_stored_refs is False


def test_a_nested_group_reference_is_not_a_templated_text():
    class PromptedChild(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PROMPTEDCHILD_")

        prompt: TemplatedText | None = None

    class PromptedParent(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PROMPTEDPARENT_")

        child: PromptedChild = Field(default_factory=PromptedChild)

    assert _field("PromptedParent", "child").names_stored_refs is False
    assert _field("PromptedChild", "prompt").names_stored_refs is True


class _Wrapped(BaseModel):
    prompt: TemplatedText


class _WrappedBesidePlain(BaseModel):
    prompt: TemplatedText | None = None
    label: str = "l"
    counts: dict[str, int] = Field(default_factory=dict)


@pytest.mark.parametrize(
    "annotation",
    [
        list[TemplatedText],
        Sequence[TemplatedText],
        dict[str, TemplatedText],
        _Wrapped,
        _Wrapped | None,
        TemplatedText | list[TemplatedText],
        _WrappedBesidePlain,
    ],
    ids=["list", "sequence", "dict", "model", "optional-model", "union-with-list", "model-with-a-plain-sibling"],
)
def test_a_templated_text_nested_in_another_shape_marks_the_field_as_holding_one(annotation):
    class NestedPromptSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NESTEDPROMPT_")

        prompts: annotation | None = None  # pyright: ignore[reportInvalidTypeForm]

    field = _field("NestedPromptSettings", "prompts")
    assert field.names_stored_refs is True
    assert field.annotation == (annotation | None)


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")

    prompt: TemplatedText


class _UntypedBeside(BaseModel):
    prompt: TemplatedText
    params: dict[str, Any] = Field(default_factory=dict)


class _AnyBeside(BaseModel):
    prompt: TemplatedText
    payload: Any = Field(default=None, description="free-form")


class _AnyWithExtraBeside(BaseModel):
    prompt: TemplatedText
    payload: Any = Field(default=None, json_schema_extra={"x-ui": "code"})


class _JsonBeside(BaseModel):
    prompt: TemplatedText
    payload: Json[Any] = None


class _BareJsonBeside(BaseModel):
    prompt: TemplatedText
    payload: Json = None


class _JsonValueBeside(BaseModel):
    prompt: TemplatedText
    payload: JsonValue = None


def _refused(annotation: Any, position: str, fault: str) -> None:
    refusal = f"field 'prompts' names stored files and its position {position!r} {fault}"
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class UnreadPromptSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="UNREADPROMPT_")

            prompts: annotation | None = None  # pyright: ignore[reportInvalidTypeForm]


_UNTYPED = "takes a value of any shape, so the stored files it names cannot be read; declare its type"


@pytest.mark.parametrize(
    ("annotation", "position"),
    [
        (TemplatedText | dict[str, Any], "prompts.*"),
        (TemplatedText | dict[Annotated[str, StringConstraints(pattern="^p")], Any], "prompts.*"),
        (TemplatedText | Any, "prompts"),
        (TemplatedText | list[Any], "prompts[]"),
        (_UntypedBeside, "prompts.params.*"),
        (_AnyBeside, "prompts.payload"),
        (_AnyWithExtraBeside, "prompts.payload"),
        (_JsonBeside, "prompts.payload"),
        (_BareJsonBeside, "prompts.payload"),
        (_JsonValueBeside, "prompts.payload"),
        (TemplatedText | dict, "prompts.*"),
        (dict[str, _UntypedBeside], "prompts.*.params.*"),
    ],
    ids=[
        "mapping-of-any",
        "patterned-mapping-of-any",
        "any",
        "list-of-any",
        "model-field-mapping-of-any",
        "model-field-of-any",
        "model-field-of-any-with-a-schema-extra",
        "model-field-of-json-any",
        "model-field-of-bare-json",
        "model-field-of-json-value",
        "bare-mapping",
        "mapping-of-such-a-model",
    ],
)
def test_a_field_holding_a_templated_text_beside_an_untyped_position_is_refused_naming_it(annotation, position):
    _refused(annotation, position, _UNTYPED)


@dataclasses.dataclass
class _DataclassHolder:
    prompt: TemplatedText


class _TypedDictHolder(TypedDict):
    prompt: TemplatedText


class _NamedTupleHolder(NamedTuple):
    prompt: TemplatedText


_UNREAD_KIND = (
    "takes a value of a kind the platform does not read; declare it a templated text, a model, a list, a tuple, "
    "a set, a typed mapping or a scalar"
)


@pytest.mark.parametrize(
    "annotation",
    [_DataclassHolder | TemplatedText, _TypedDictHolder | TemplatedText, _NamedTupleHolder | TemplatedText],
    ids=["dataclass", "typed-dict", "named-tuple"],
)
def test_a_field_holding_a_templated_text_beside_a_kind_the_platform_does_not_read_is_refused_naming_it(annotation):
    _refused(annotation, "prompts", _UNREAD_KIND)


@pytest.mark.parametrize(
    "annotation",
    [_DataclassHolder, _TypedDictHolder, _NamedTupleHolder],
    ids=["dataclass", "typed-dict", "named-tuple"],
)
def test_a_field_of_a_kind_the_platform_does_not_read_is_refused_naming_it_though_it_declares_no_text(annotation):
    refusal = f"field 'holder' at its position 'holder' {_UNREAD_KIND}"
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class HolderSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="HOLDER_")

            holder: annotation | None = None  # pyright: ignore[reportInvalidTypeForm]


def test_a_field_holding_a_model_that_allows_extra_fields_is_refused_naming_it():
    _refused(
        _Open,
        "prompts",
        "admits fields of no declared type, so the stored files they name cannot be read; declare its fields",
    )


@pytest.mark.parametrize(
    "annotation",
    [TemplatedText | dict[str, str], TemplatedText | list[int], TemplatedText | set[str]],
    ids=["mapping-of-str", "list-of-int", "set-of-str"],
)
def test_a_typed_position_beside_a_templated_text_is_accepted_and_flagged(annotation):
    class TypedPromptSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="TYPEDPROMPT_")

        prompts: annotation | None = None  # pyright: ignore[reportInvalidTypeForm]

    assert _field("TypedPromptSettings", "prompts").names_stored_refs is True


@pytest.mark.parametrize(
    "annotation",
    [dict[str, Any] | None, Any, dict | None, frozenset[str] | None, JsonValue],
    ids=["mapping-of-any", "any", "bare-dict", "frozenset-of-str", "json-value"],
)
def test_a_field_naming_no_stored_reference_registers_unflagged(annotation):
    class UntypedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="UNTYPED_")

        params: annotation = None  # pyright: ignore[reportInvalidTypeForm]

    assert _field("UntypedSettings", "params").names_stored_refs is False


class _Handler(BaseModel):
    expr: TemplatedText | None = None
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class _UnmarkedHandler(BaseModel):
    expr: TemplatedText | None = None
    tool: str | None = None
    tool_kwargs: dict[str, Any] = Field(default_factory=dict)


class _CallOnly(BaseModel):
    tool: str
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class _NoSibling(BaseModel):
    expr: TemplatedText | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class _NumberSibling(BaseModel):
    tool: int = 0
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


def test_a_templated_text_beside_tool_kwargs_declared_for_their_tool_registers_marked():
    class HandlerSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="HANDLER_")

        handler: _Handler | None = None

    assert _field("HandlerSettings", "handler").names_stored_refs is True


def test_the_same_tool_kwargs_undeclared_are_refused_naming_the_position():
    refusal = (
        "field 'handler' names stored files and its position 'handler.tool_kwargs.*' takes a value of any shape, "
        "so the stored files it names cannot be read; declare its type"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class UnmarkedHandlerSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="UNMARKEDHANDLER_")

            handler: _UnmarkedHandler | None = None


def test_a_field_whose_only_stored_reference_is_a_declared_tool_call_is_marked():
    class CallSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="CALL_")

        call: _CallOnly | None = None

    assert _field("CallSettings", "call").names_stored_refs is True


@pytest.mark.parametrize("shape", [_NoSibling, _NumberSibling], ids=["absent", "not-a-string"])
def test_tool_kwargs_whose_named_sibling_is_no_string_field_are_refused_naming_the_field(shape):
    refusal = (
        "field 'handler' names stored files and its position 'handler.tool_kwargs' takes the kwargs of the tool "
        "its sibling 'tool' names, and that sibling is no string field, so the stored files it names cannot be "
        "read; declare 'tool' a string field beside it"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class BadSiblingSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="BADSIBLING_")

            handler: shape | None = None  # pyright: ignore[reportInvalidTypeForm]


class _AliasedSibling(BaseModel):
    tool: str | None = Field(default=None, alias="toolName")
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class _AliasNamedSibling(BaseModel):
    tool: str | None = Field(default=None, alias="toolName")
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("toolName")] = Field(default_factory=dict)


class _NullableMarked(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any] | None, ToolKwargsOf("tool")] = None


@pytest.mark.parametrize("shape", [_AliasedSibling, _NullableMarked], ids=["aliased-sibling", "nullable-mapping"])
def test_tool_kwargs_declared_for_a_string_sibling_by_its_field_name_register_marked(shape):
    class PairedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PAIRED_")

        handler: shape | None = None  # pyright: ignore[reportInvalidTypeForm]

    assert _field("PairedSettings", "handler").names_stored_refs is True


def test_tool_kwargs_naming_their_sibling_by_its_alias_are_refused_naming_the_field():
    refusal = (
        "field 'handler' names stored files and its position 'handler.tool_kwargs' takes the kwargs of the tool "
        "its sibling 'toolName' names, and that sibling is no string field, so the stored files it names cannot be "
        "read; declare 'toolName' a string field beside it"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class AliasNamedSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="ALIASNAMED_")

            handler: _AliasNamedSibling | None = None


class _MarkedText(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[str, ToolKwargsOf("tool")] = ""


def test_tool_kwargs_marked_on_a_field_that_is_no_mapping_are_refused_naming_the_field():
    refusal = (
        "field 'handler' names stored files and its position 'handler.tool_kwargs' carries the tool-kwargs mark "
        "on a field that is no mapping, so the stored files it names cannot be read; declare it a mapping"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class MarkedTextSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="MARKEDTEXT_")

            handler: _MarkedText | None = None


class _OptionalMarked(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] | None = None


def test_tool_kwargs_marked_inside_a_union_are_refused_naming_the_position():
    refusal = (
        "field 'handler' names stored files and its position 'handler.tool_kwargs' carries the tool-kwargs mark "
        "inside its type rather than on the whole field, so the stored files it names cannot be read; mark the "
        "whole field's type"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class OptionalMarkedSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="OPTIONALMARKED_")

            handler: _OptionalMarked | None = None


def test_a_tool_call_pair_declared_on_a_settings_class_itself_is_refused_naming_the_kwargs():
    refusal = (
        "field 'tool_kwargs' names stored files and its position 'tool_kwargs' carries the tool-kwargs mark on a "
        "value read on its own, with no tool field beside it, so the stored files it names cannot be read; hold "
        "the tool and its kwargs as two fields of one model"
    )
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):

        class TopPairSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="TOPPAIR_")

            tool: str | None = None
            tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


def test_a_field_info_no_extraction_made_carries_no_annotation():
    info = SettingsFieldInfo(
        name="prompt", env_var="P", type="object", required=False, secret=False, accepted_env_vars=["P"]
    )
    with pytest.raises(RuntimeError, match="settings field 'prompt' carries no type annotation"):
        _ = info.annotation


def test_reload_override_on_optional_field_is_honored():
    class OptionalReloadSettings(TaiBaseSettings):
        reload_class: ClassVar[ReloadClass] = "recycle"
        model_config = SettingsConfigDict(env_prefix="OPTIONALRELOAD_")

        pinned: Annotated[int, Field(json_schema_extra={"reload": "excluded"})] | None = None
        rebuilt: int | None = None

    # The override rides Annotated metadata nested in the Optional and still wins;
    # a sibling nullable field with no override keeps the class disposition.
    assert _field("OptionalReloadSettings", "pinned").reload_class == "excluded"
    assert _field("OptionalReloadSettings", "rebuilt").reload_class == "recycle"


@pytest.mark.parametrize("disposition", ["recycle", "excluded"])
def test_a_group_of_one_respawn_class_changes_only_by_respawn(disposition):
    class RespawnClassSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RESPAWNCLASS_")
        reload_class: ClassVar[ReloadClass] = cast(ReloadClass, disposition)

        value: int = 1

    assert changes_only_by_respawn(RespawnClassSettings) is True


def test_a_hot_group_does_not_change_only_by_respawn():
    class PlainHotSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PLAINHOT_")

        value: int = 1

    assert changes_only_by_respawn(PlainHotSettings) is False


def test_one_hot_field_on_a_recycle_group_means_it_does_not_change_only_by_respawn():
    class OneHotFieldSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="ONEHOTFIELD_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        rebuilt: int = 1
        live: int = Field(default=2, json_schema_extra={"reload": "hot"})

    assert changes_only_by_respawn(OneHotFieldSettings) is False


def test_every_field_overridden_to_a_respawn_class_on_a_hot_group_changes_only_by_respawn():
    class EveryFieldOverriddenSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="EVERYFIELDOVERRIDDEN_")

        rebuilt: int = Field(default=1, json_schema_extra={"reload": "recycle"})
        pinned: Annotated[int, Field(json_schema_extra={"reload": "excluded"})] | None = None

    assert changes_only_by_respawn(EveryFieldOverriddenSettings) is True


def test_a_nested_group_is_judged_by_its_own_registered_fields():
    class RecycleChildSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RECYCLECHILD_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        url: str = ""

    class HotChildSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="HOTCHILD_")

        flag: bool = True

    class RecycleOverRecycleSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RECYCLEOVERRECYCLE_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        child: RecycleChildSettings = Field(default_factory=RecycleChildSettings)
        namespace: str = "tai"

    class RecycleOverHotSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RECYCLEOVERHOT_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        child: HotChildSettings | None = None

    assert changes_only_by_respawn(RecycleOverRecycleSettings) is True
    # The reference row carries its owner's class; the nested group's own hot field decides.
    assert changes_only_by_respawn(RecycleOverHotSettings) is False


def test_a_nested_group_that_is_not_registered_means_it_does_not_change_only_by_respawn():
    class UnregisteredChild(BaseSettings):
        flag: bool = True

    class RecycleOverUnregisteredSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RECYCLEOVERUNREGISTERED_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        child: UnregisteredChild = Field(default_factory=UnregisteredChild)

    assert changes_only_by_respawn(RecycleOverUnregisteredSettings) is False


def test_an_unregistered_class_does_not_change_only_by_respawn():
    class PlainSettings(BaseSettings):
        value: int = 1

    class ExcludedRecycleBase(TaiBaseSettings):
        reload_class: ClassVar[ReloadClass] = "recycle"
        registry_exclude: ClassVar[bool] = True

        value: int = 1

    class NoFieldRecycleSettings(TaiBaseSettings):
        reload_class: ClassVar[ReloadClass] = "recycle"

    assert changes_only_by_respawn(PlainSettings) is False
    assert changes_only_by_respawn(ExcludedRecycleBase) is False
    assert changes_only_by_respawn(NoFieldRecycleSettings) is False


class SelfNestingRecycleSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFNESTINGRECYCLE_")
    reload_class: ClassVar[ReloadClass] = "recycle"

    url: str = ""
    inner: "SelfNestingRecycleSettings | None" = None


def test_a_group_that_nests_itself_does_not_change_only_by_respawn():
    _register(SelfNestingRecycleSettings)

    assert changes_only_by_respawn(SelfNestingRecycleSettings) is False


# -- the env a respawn-class value is bound under -------------------------------------------------


def _bound_group(prefix: str = "BOUNDPOOL_") -> type[TaiBaseSettings]:
    """Define (or re-define under the same qualified name, as a module re-import does) a recycle-class group."""

    class BoundPoolSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix=prefix)
        reload_class: ClassVar[ReloadClass] = "recycle"

        url: str = ""

    return BoundPoolSettings


def _bound_values() -> dict[str, str | None]:
    """The value each bound env var was bound under, read as the settings layer reads it."""
    bindings = respawn_class_env._BOUND_ENV
    assert bindings is not None
    return {var: settings_field_env_value(bound.env, bound.group, bound.field) for var, bound in bindings.items()}


def _nesting_group(delimiter: str | None = None) -> type[TaiBaseSettings]:
    """A hot group that nests the recycle-class pool group under ``BOUNDHOLDER_POOL``."""

    class BoundHeldPoolSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDHOLDER_POOL_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        url: str = ""

    class BoundHolderSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDHOLDER_", env_nested_delimiter=delimiter)

        pool: BoundHeldPoolSettings = Field(default_factory=BoundHeldPoolSettings)

    return BoundHolderSettings


def test_a_value_changed_under_the_nesting_group_s_json_name_is_in_the_drift(monkeypatch):
    holder = _nesting_group()
    bind_respawn_class_env()

    monkeypatch.setenv("BOUNDHOLDER_POOL", json.dumps({"url": "redis://b"}))

    assert holder().model_dump()["pool"]["url"] == "redis://b"
    assert respawn_class_env_drift() == frozenset({"BOUNDHOLDER_POOL_URL"})


def test_a_value_changed_under_a_delimited_name_is_in_the_drift(monkeypatch):
    holder = _nesting_group(delimiter="__")
    bind_respawn_class_env()

    monkeypatch.setenv("BOUNDHOLDER_POOL__URL", "redis://b")

    assert holder().model_dump()["pool"]["url"] == "redis://b"
    assert respawn_class_env_drift() == frozenset({"BOUNDHOLDER_POOL_URL"})


def _defaulted_group() -> type[TaiBaseSettings]:
    """A recycle-class group whose URL falls back to the platform-wide default."""

    class BoundDefaultedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDDEFAULTED_")
        reload_class: ClassVar[ReloadClass] = "recycle"
        tai_default_fields: ClassVar[dict[str, str]] = {"url": "redis_url"}

        url: str | None = None

    return BoundDefaultedSettings


def test_a_changed_platform_default_a_field_falls_back_to_is_in_the_drift(monkeypatch):
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://a")
    _defaulted_group()
    bind_respawn_class_env()

    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://b")

    assert respawn_class_env_drift() == frozenset({"BOUNDDEFAULTED_URL"})


def test_a_changed_platform_default_behind_a_field_s_own_value_is_not_in_the_drift(monkeypatch):
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://a")
    monkeypatch.setenv("BOUNDDEFAULTED_URL", "redis://own")
    _defaulted_group()
    bind_respawn_class_env()

    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://b")

    assert respawn_class_env_drift() == frozenset()


def test_a_nesting_group_registered_after_its_nested_group_drifts_nothing(monkeypatch):
    monkeypatch.setenv("BOUNDHOLDER_POOL", json.dumps({"url": "redis://a"}))
    bind_respawn_class_env()

    _nesting_group()

    assert respawn_class_env_drift() == frozenset()


def test_a_group_registered_before_the_bind_is_bound_to_the_bind_s_value(monkeypatch):
    monkeypatch.delenv("BOUNDPOOL_URL", raising=False)
    _bound_group()
    # A store-only value bridged after the group's class was imported.
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")

    bind_respawn_class_env()

    assert respawn_class_env_drift() == frozenset()


def test_a_group_registered_after_the_bind_is_bound_to_the_value_in_place(monkeypatch):
    monkeypatch.delenv("BOUNDPOOL_URL", raising=False)
    bind_respawn_class_env()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")

    _bound_group()

    assert respawn_class_env_drift() == frozenset()


def test_a_value_changed_after_it_was_bound_is_in_the_drift(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()

    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    assert respawn_class_env_drift() == frozenset({"BOUNDPOOL_URL"})


def test_a_value_set_under_another_spelling_of_its_name_is_in_the_drift(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()

    # Set after the upper-case spelling, the lower-case one is the value the settings layer reads.
    monkeypatch.setenv("boundpool_url", "redis://b")

    assert respawn_class_env_drift() == frozenset({"BOUNDPOOL_URL"})


def test_the_bind_not_a_later_equal_write_is_the_baseline(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()

    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    assert respawn_class_env_drift() == frozenset({"BOUNDPOOL_URL"})


def test_a_value_written_back_unchanged_is_not_in_the_drift(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()

    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")

    assert respawn_class_env_drift() == frozenset()


def test_a_removed_value_is_in_the_drift(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()

    monkeypatch.delenv("BOUNDPOOL_URL")

    assert respawn_class_env_drift() == frozenset({"BOUNDPOOL_URL"})


def test_an_empty_value_reads_as_the_absent_one_it_was_bound_as(monkeypatch):
    monkeypatch.delenv("BOUNDPOOL_URL", raising=False)
    _bound_group()
    bind_respawn_class_env()

    monkeypatch.setenv("BOUNDPOOL_URL", "")

    assert respawn_class_env_drift() == frozenset()


def test_nothing_is_in_the_drift_right_after_the_bind(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()

    bind_respawn_class_env()

    assert respawn_class_env_drift() == frozenset()


def test_a_re_registration_keeps_the_first_bound_value(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    bind_respawn_class_env()
    _bound_group()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    _bound_group()

    assert respawn_class_env_drift() == frozenset({"BOUNDPOOL_URL"})


def test_a_second_group_naming_the_same_var_does_not_re_bind_it(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    bind_respawn_class_env()
    _bound_group()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    class SecondPoolSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDPOOL_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        url: str = ""

    assert respawn_class_env_drift() == frozenset({"BOUNDPOOL_URL"})


def test_a_hot_field_is_never_bound(monkeypatch):
    monkeypatch.setenv("BOUNDHOT_FLAG", "1")
    bind_respawn_class_env()

    class BoundHotSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDHOT_")

        flag: str = ""

    monkeypatch.setenv("BOUNDHOT_FLAG", "2")

    assert respawn_class_env_drift() == frozenset()
    assert _bound_values() == {}


def test_a_field_overridden_excluded_on_a_hot_group_is_bound(monkeypatch):
    monkeypatch.setenv("BOUNDPINNED_MODE", "a")
    bind_respawn_class_env()

    class BoundPinnedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDPINNED_")

        mode: str = Field(default="", json_schema_extra={"reload": "excluded"})
        live: str = ""

    assert _bound_values() == {"BOUNDPINNED_MODE": "a"}


def test_a_nested_group_reference_binds_no_var_of_its_own(monkeypatch):
    bind_respawn_class_env()

    class BoundHotChildSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDHOTCHILD_")

        flag: str = ""

    class BoundParentSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="BOUNDPARENT_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        child: BoundHotChildSettings | None = None

    assert _bound_values() == {}


def test_while_unbound_the_drift_is_empty_and_a_registration_binds_nothing(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    assert respawn_class_env_drift() == frozenset()
    assert respawn_class_env._BOUND_ENV is None


def test_an_unbind_drops_the_bound_values(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    unbind_respawn_class_env()

    assert respawn_class_env_drift() == frozenset()


def test_a_second_bind_overwrites_every_bound_value(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    bind_respawn_class_env()

    assert respawn_class_env_drift() == frozenset()


def test_a_restore_drops_the_bindings_a_registration_made_after_the_snapshot(monkeypatch):
    monkeypatch.delenv("BOUNDPOOL_URL", raising=False)
    bind_respawn_class_env()
    bindings = respawn_class_bindings()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    monkeypatch.delenv("BOUNDPOOL_URL")

    restore_respawn_class_bindings(bindings)

    assert respawn_class_env_drift() == frozenset()
    assert _bound_values() == {}


def test_a_group_re_registered_after_a_restore_binds_under_the_env_then(monkeypatch):
    monkeypatch.delenv("BOUNDPOOL_URL", raising=False)
    bind_respawn_class_env()
    bindings = respawn_class_bindings()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    restore_respawn_class_bindings(bindings)
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")

    _bound_group()

    assert _bound_values() == {"BOUNDPOOL_URL": "redis://b"}


def test_a_restore_puts_back_the_bindings_held_at_the_snapshot(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()
    bindings = respawn_class_bindings()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://b")
    bind_respawn_class_env()

    restore_respawn_class_bindings(bindings)

    assert _bound_values() == {"BOUNDPOOL_URL": "redis://a"}
    assert respawn_class_env_drift() == frozenset({"BOUNDPOOL_URL"})


def test_a_snapshot_taken_while_unbound_restores_to_unbound(monkeypatch):
    bindings = respawn_class_bindings()
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://a")
    _bound_group()
    bind_respawn_class_env()

    restore_respawn_class_bindings(bindings)

    assert respawn_class_env._BOUND_ENV is None


@pytest.fixture
def _no_registration_listeners(monkeypatch):
    """Run the test with only the registration listeners it subscribes itself."""
    monkeypatch.setattr(registry, "_REGISTRATION_LISTENERS", [])


@pytest.mark.usefixtures("_no_registration_listeners")
def test_a_listener_is_called_with_each_registration_once_the_group_is_registered():
    seen: list[tuple[str, bool]] = []

    def listener(info: SettingsClassInfo) -> None:
        seen.append((info.name, any(group.qualname == info.qualname for group in registered_settings())))

    on_settings_registered(listener)
    _bound_group()
    _bound_group()

    assert seen == [("BoundPoolSettings", True), ("BoundPoolSettings", True)]


@pytest.mark.usefixtures("_no_registration_listeners")
def test_a_listener_is_subscribed_once():
    calls: list[str] = []

    def listener(info: SettingsClassInfo) -> None:
        calls.append(info.name)

    assert on_settings_registered(listener) is listener
    on_settings_registered(listener)
    _bound_group()

    assert calls == ["BoundPoolSettings"]


@pytest.mark.usefixtures("_no_registration_listeners")
def test_a_listener_edits_the_env_the_registration_binds(monkeypatch):
    monkeypatch.setenv("BOUNDPOOL_URL", "redis://stored")
    bind_respawn_class_env()

    def listener(info: SettingsClassInfo) -> None:
        monkeypatch.setenv("BOUNDPOOL_URL", "redis://deployment")

    on_settings_registered(listener)
    _bound_group()

    assert _bound_values() == {"BOUNDPOOL_URL": "redis://deployment"}


@pytest.mark.usefixtures("_no_registration_listeners")
def test_a_listener_failure_fails_the_class_definition():
    def listener(info: SettingsClassInfo) -> None:
        raise RuntimeError("listener failed")

    on_settings_registered(listener)

    with pytest.raises(RuntimeError, match="listener failed"):
        _bound_group()


def _registered_names() -> set[str]:
    return {info.name for info in registered_settings()}


def test_registered_only_holds_the_given_groups_alone_for_the_block_and_puts_the_earlier_ones_back():
    _bound_group()

    class HeldSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="HELD_")

        name: str = ""

    with registered_only(HeldSettings):
        assert _registered_names() == {"HeldSettings"}

    assert _registered_names() == {"BoundPoolSettings", "HeldSettings"}


def test_registered_only_drops_the_bound_respawn_class_env_on_entry_and_on_exit():
    _bound_group()
    bind_respawn_class_env()

    with registered_only():
        assert respawn_class_env._BOUND_ENV is None
        bind_respawn_class_env()

    assert respawn_class_env._BOUND_ENV is None


@pytest.mark.usefixtures("_no_registration_listeners")
def test_registered_only_puts_the_earlier_registrations_back_without_calling_a_listener():
    _bound_group()
    calls: list[str] = []
    on_settings_registered(lambda info: calls.append(info.name))

    with registered_only():
        pass

    assert calls == []
    assert _registered_names() == {"BoundPoolSettings"}


@pytest.mark.usefixtures("_no_registration_listeners")
def test_registrations_kept_drops_a_group_registered_in_the_block_and_restores_the_entry_ones_without_a_listener():
    _bound_group()
    calls: list[str] = []
    on_settings_registered(lambda info: calls.append(info.name))

    with registrations_kept():

        class KeptOutSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="KEPTOUT_")

            name: str = ""

        assert _registered_names() == {"BoundPoolSettings", "KeptOutSettings"}

    assert calls == ["KeptOutSettings"]
    assert _registered_names() == {"BoundPoolSettings"}


class TakenOutSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="TAKENOUT_")
    reload_class: ClassVar[ReloadClass] = "recycle"

    url: str = ""


_THIS_PACKAGE = __name__.partition(".")[0]


@pytest.mark.usefixtures("_no_registration_listeners")
def test_a_restore_takes_out_the_groups_registered_since_and_puts_back_the_replaced_one_without_a_listener():
    _bound_group()
    before = settings_registrations()
    (first,) = registry._registered_infos()
    calls: list[str] = []
    on_settings_registered(lambda info: calls.append(info.name))
    _bound_group()
    registry._register(TakenOutSettings)

    restore_settings_registrations(before)

    assert calls == ["BoundPoolSettings", "TakenOutSettings"]
    assert registry._registered_infos() == [first]
    assert registry._registered_infos()[0] is first


@pytest.mark.usefixtures("_no_registration_listeners")
def test_a_group_taken_out_registers_again_and_binds_when_its_package_is_named(monkeypatch):
    bind_respawn_class_env()
    before, bindings = settings_registrations(), respawn_class_bindings()
    registry._register(TakenOutSettings)
    restore_settings_registrations(before)
    restore_respawn_class_bindings(bindings)
    monkeypatch.setenv("TAKENOUT_URL", "redis://b")
    calls: list[str] = []
    on_settings_registered(lambda info: calls.append(info.name))

    register_settings_again({"another_package"})
    assert _registered_names() == set()

    register_settings_again({_THIS_PACKAGE})
    register_settings_again({_THIS_PACKAGE})

    assert _registered_names() == {"TakenOutSettings"}
    assert calls == ["TakenOutSettings"]
    assert _bound_values() == {"TAKENOUT_URL": "redis://b"}


def test_a_group_taken_out_whose_module_holds_it_no_more_does_not_register_again(monkeypatch):
    before = settings_registrations()
    registry._register(TakenOutSettings)
    restore_settings_registrations(before)
    monkeypatch.delattr(sys.modules[__name__], "TakenOutSettings")

    register_settings_again({_THIS_PACKAGE})

    assert _registered_names() == set()
    assert registry._TAKEN_OUT == {}


def test_a_group_taken_out_whose_module_is_imported_no_more_is_let_go_of(monkeypatch):
    before = settings_registrations()
    registry._register(TakenOutSettings)
    restore_settings_registrations(before)
    monkeypatch.delitem(sys.modules, TakenOutSettings.__module__)

    register_settings_again({_THIS_PACKAGE})

    assert _registered_names() == set()
    assert registry._TAKEN_OUT == {}
