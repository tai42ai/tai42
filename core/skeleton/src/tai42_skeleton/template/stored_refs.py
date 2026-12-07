"""The stored template ids a stored model names, at their sites, one reader per stored shape.

A slot names a stored id by its ``id`` or by an inline body that loads one (:func:`stored_ids_named`).
The settings are a stored shape too: every registered field whose type is a templated text.

A write door checks the ids its reader answers before it stores the model, and the template
delete doors read the same lists to find what still names an id.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from pydantic import ValidationError
from tai42_contract.conversations import ConversationRoute
from tai42_contract.hooks import HookRegister
from tai42_contract.interactions import ParkableDoorMixin
from tai42_contract.states import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_kit.settings import registered_settings, settings_field_env_value

from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.template.stored_names import stored_ids_named


def _ref(text: TemplatedText | None, site: str) -> list[TemplateRef]:
    if text is None:
        return []
    return [TemplateRef(id=resource_id, site=site) for resource_id in stored_ids_named(text)]


def door_contract_template_refs(fields: ParkableDoorMixin) -> list[TemplateRef]:
    """The four door expressions: sites ``start_expr``, ``cancel_expr``, ``resume_expr``, ``extras_expr``."""
    return [
        *_ref(fields.start_expr, "start_expr"),
        *_ref(fields.cancel_expr, "cancel_expr"),
        *_ref(fields.resume_expr, "resume_expr"),
        *_ref(fields.extras_expr, "extras_expr"),
    ]


def hook_template_refs(params: HookRegister) -> list[TemplateRef]:
    """A hook's ``condition``, ``subject.key_expr``, then its four door expressions."""
    key_expr = params.subject.key_expr if params.subject is not None else None
    return [
        *_ref(params.condition, "condition"),
        *_ref(key_expr, "subject.key_expr"),
        *door_contract_template_refs(params),
    ]


def route_template_refs(route: ConversationRoute) -> list[TemplateRef]:
    """A conversation route's four door expressions, then ``reply_expr``."""
    return [*door_contract_template_refs(route), *_ref(route.reply_expr, "reply_expr")]


def condition_template_refs(condition: TemplatedText | Mapping[str, Any] | None) -> list[TemplateRef]:
    """A policy's or role's ``condition``; a mapping (the stored row's form) is parsed first.

    A malformed mapping raises the parse's ``ValueError``.
    """
    if isinstance(condition, Mapping):
        condition = TemplatedText.model_validate(condition)
    return _ref(condition, "condition")


def binding_template_refs(binding: StateBinding) -> list[TemplateRef]:
    """Each stored id a state binding's slots name, in field order.

    Sites read ``states[<i>].subject_expr``, ``states[<i>].scope_expr``,
    ``states[<i>].input_injections[<j>].jq`` and ``states[<i>].updates[<j>].jq|adapter|op_id``.
    """
    refs: list[TemplateRef] = []
    for i, attach in enumerate(binding.states):
        refs += _ref(attach.subject_expr, f"states[{i}].subject_expr")
        refs += _ref(attach.scope_expr, f"states[{i}].scope_expr")
        for j, injection in enumerate(attach.input_injections):
            refs += _ref(injection.jq, f"states[{i}].input_injections[{j}].jq")
        for j, update in enumerate(attach.updates):
            refs += _ref(update.jq, f"states[{i}].updates[{j}].jq")
            refs += _ref(update.adapter, f"states[{i}].updates[{j}].adapter")
            refs += _ref(update.op_id, f"states[{i}].updates[{j}].op_id")
    return refs


class TemplatedSetting(NamedTuple):
    """A templated-text setting an env sets: its env var, its site (the field's name) and its raw value."""

    env_var: str
    site: str
    raw: str


def templated_settings(env: Mapping[str, str]) -> list[TemplatedSetting]:
    """Each templated-text setting ``env`` gives a value, read as the settings layer reads it, in registration order."""
    found: list[TemplatedSetting] = []
    for info in registered_settings():
        for field in info.fields:
            if not field.templated_text:
                continue
            raw = settings_field_env_value(env, info.qualname, field)
            if raw is not None:
                found.append(TemplatedSetting(env_var=field.env_var, site=field.name, raw=raw))
    return found


def setting_template_refs(setting: TemplatedSetting) -> list[TemplateRef]:
    """The stored ids ``setting``'s value names at its site.

    A value that is no templated text raises ``ValueError`` naming the setting.
    """
    try:
        text = TemplatedText.model_validate_json(setting.raw)
    except ValidationError as exc:
        refusals = refusals_text(TemplatedText, exc)
        raise ValueError(f"setting {setting.env_var} is not a templated text: {refusals}") from exc
    return _ref(text, setting.site)


def settings_template_refs(env: Mapping[str, str]) -> list[tuple[str, list[TemplateRef]]]:
    """Each templated-text setting ``env`` gives a value naming stored ids: its env var and its refs."""
    return [(setting.env_var, refs) for setting in templated_settings(env) if (refs := setting_template_refs(setting))]


__all__ = [
    "TemplatedSetting",
    "binding_template_refs",
    "condition_template_refs",
    "door_contract_template_refs",
    "hook_template_refs",
    "route_template_refs",
    "setting_template_refs",
    "settings_template_refs",
    "templated_settings",
]
