"""What a form field's list of choices is, on every surface that draws one.

A field's list is the one its property declares, or the one that comes with a send or from a
reaction, which replaces it. Both are a list of :class:`FormOption`. A declared list is an ``enum`` of
the values, or, to show names in their place, a ``oneOf`` whose every member is one choice: its value
as ``const``, its name as ``title`` and an optional second line as ``description``.
"""

from __future__ import annotations

from typing import Any, Final, cast

from pydantic import BaseModel, ConfigDict, field_validator

#: The most choices a surface draws as a radio group; it draws a longer list as a dropdown.
RADIO_OPTION_THRESHOLD: Final = 5

#: The words a boolean's true and false are drawn in where the caller sets none.
BOOLEAN_WORDS: Final = ("Yes", "No")


class FormOption(BaseModel):
    """One per-send choice for a form field. Frozen.

    ``value`` is the string submitted as the answer, ``label`` (when set) is shown
    to the human in its place, and ``description`` (when set) is an OPTIONAL secondary
    line shown under ``label`` — a surface keeps a short label and moves the rest (a
    time, a price) onto the second line. A per-send option list REPLACES a property's
    declared list for ONE send — the published form is unchanged, so a variant needs
    no re-publish. The ``description`` carries content, so a surface whose control has
    no native second-line affordance draws it by that surface's own documented rule —
    never silently drops it; a per-medium length cap is each channel's own.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str
    label: str | None = None
    description: str | None = None

    @field_validator("value")
    @classmethod
    def _value_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("form option value must be non-blank")
        return value

    @field_validator("label")
    @classmethod
    def _label_non_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("form option label must be non-blank when present")
        return value

    @field_validator("description")
    @classmethod
    def _description_non_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("form option description must be non-blank when present")
        return value


def choice_schema(prop: dict[str, Any]) -> dict[str, Any] | None:
    """The schema that holds a field's choice list: a string itself, an array of strings its ``items``.

    ``None`` for any other property: no surface draws a list of choices for it.
    """
    if prop.get("type") == "string":
        return prop
    items = prop.get("items")
    if prop.get("type") == "array" and isinstance(items, dict):
        items = cast("dict[str, Any]", items)
        return items if items.get("type") == "string" else None
    return None


_NAMED_CHOICE_KEYS: Final = frozenset({"const", "title", "description"})


def _is_named_choice(member: Any) -> bool:
    if not isinstance(member, dict):
        return False
    choice = cast("dict[str, Any]", member)
    words = [choice[key] for key in ("title", "description") if key in choice]
    return (
        isinstance(choice.get("const"), str)
        and set(choice) <= _NAMED_CHOICE_KEYS
        and all(isinstance(word, str) and word.strip() for word in words)
    )


def named_choices(schema: dict[str, Any]) -> list[FormOption] | None:
    """The choices a string schema declares as a ``oneOf`` of consts, or ``None`` for any other ``oneOf``."""
    members = schema.get("oneOf")
    if not isinstance(members, list) or not members:
        return None
    choices = cast("list[dict[str, Any]]", members)
    if not all(_is_named_choice(member) for member in choices):
        return None
    return [
        FormOption.model_construct(
            value=member["const"], label=member.get("title"), description=member.get("description")
        )
        for member in choices
    ]


def check_named_choices(subject: str, schema: dict[str, Any]) -> None:
    """Refuse a string schema whose ``oneOf`` is meant as a choice list but is not one, naming ``subject``.

    A ``oneOf`` with a ``const`` in any member is meant as one; any other is a rule the answer is judged by.
    """
    members = schema.get("oneOf")
    if not isinstance(members, list):
        return
    if not any(isinstance(member, dict) and "const" in member for member in cast("list[Any]", members)):
        return
    if schema.get("enum") is not None:
        raise ValueError(f"{subject} declares its choices twice, as an enum and as a oneOf of consts; keep one")
    choices = named_choices(schema)
    if choices is None:
        raise ValueError(
            f"{subject} oneOf must hold one choice per member: a string const, with an optional non-blank title "
            f"and description and no other key"
        )
    values = [choice.value for choice in choices]
    if len(set(values)) != len(values):
        raise ValueError(f"{subject} oneOf names a const more than once, so no answer could match it")


def declared_choices(prop: dict[str, Any]) -> list[FormOption] | None:
    """The choice list a property declares, or ``None`` when it declares none."""
    schema = choice_schema(prop)
    if schema is None:
        return None
    enum = schema.get("enum")
    if not isinstance(enum, list):
        return named_choices(schema)
    # Unvalidated: a schema may list a blank choice, which a sent option may not be.
    return [FormOption.model_construct(value=str(choice)) for choice in cast("list[Any]", enum)]
