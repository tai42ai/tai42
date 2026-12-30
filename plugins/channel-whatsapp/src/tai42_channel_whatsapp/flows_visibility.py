"""Client-side ``visibleWhen`` rendering for a WhatsApp Flow form.

A field carrying a ``visibleWhen`` predicate renders under Meta's client-side
``If`` components. This module turns a screen's fields into their render VARIANTS
— the component-name suffix and the ordered ``If`` conditions each needs — wraps a
control in those ``If`` nodes, names the screen-``data`` entry each condition compares with
(:func:`compared_values`), and builds the plain ``${form.…}`` references that carry
each control's answer. A field shown for several values of a controller is drawn as one
control per case; its cases ride the ``data_exchange`` payload one reference each, and the
data endpoint keeps the shown case's value under the field's own name
(:func:`split_answer_cases`). The screen assembly in :mod:`tai42_channel_whatsapp.flows`
consumes these builders.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from tai42_contract.channels import ChannelInputError

from tai42_channel_whatsapp.flows_choices import chips_single_pick, draws_boolean_radio

# Meta's ``If`` components nest at most three deep, so a ``visibleWhen`` dependency chain
# (a field gated on a field that is itself gated, …) renders at most this many nested ``If``.
_MAX_IF_NESTING = 3

# One render VARIANT of a field: the component-name suffix it carries and the ordered list of
# ``If`` conditions that must all hold for it to show. A field with a single-valued predicate has
# one variant with an empty suffix (byte-identical to a plain ``If``); a field shown for several
# values of a controller has one variant per value, each under a distinct suffixed name.
_Variant = tuple[str, list[str]]

# One ``If`` condition of a variant: its Flow expression and the single-valued ``visibleWhen``
# predicate (``{"field", "equals"}`` or ``{"field", "notEmpty"}``) that expression checks.
_Condition = tuple[str, dict[str, Any]]


class ComparedValue(NamedTuple):
    """A value a ``visibleWhen`` compares its ``controller`` with."""

    controller: str
    value: Any


def _compared_key(cname: str, index: int) -> str:
    """The screen-``data`` key of the ``index``-th value the ``visibleWhen`` of the field drawn as ``cname`` names."""
    return f"{cname}__when_{index}"


def _named_values(predicate: dict[str, Any]) -> list[Any]:
    # The values a ``visibleWhen`` compares its controller with, none for a ``notEmpty``.
    if "in" in predicate:
        return list(predicate["in"])
    return [predicate["equals"]] if "equals" in predicate else []


def compared_values(
    fields: Iterable[str], properties: dict[str, Any], names: dict[str, str]
) -> dict[str, ComparedValue]:
    """Each value the conditions of ``fields`` compare with, by the screen-``data`` key an ``If`` reads it by.

    A field is drawn under its controlling field's conditions too, so the values those name are among them.
    Meta refuses or never matches some characters in a text written into a condition, so a condition holds
    a reference to the value instead. A controlling field the form lacks draws no condition, so its values are
    left out.
    """
    out: dict[str, ComparedValue] = {}
    read: set[str] = set()
    for field in fields:
        name = field
        while name in properties and name not in read:
            read.add(name)
            predicate = properties[name].get("visibleWhen")
            controller = str(predicate.get("field")) if isinstance(predicate, dict) else None
            if not isinstance(predicate, dict) or controller not in properties:
                break
            for index, value in enumerate(_named_values(predicate)):
                out[_compared_key(names[name], index)] = ComparedValue(controller, value)
            name = controller
    return out


def refuse_list_controllers(properties: Mapping[str, dict[str, Any]]) -> None:
    """Refuse a ``visibleWhen`` over a field whose control holds a list, which no Flow expression reads."""
    for name, prop in properties.items():
        predicate = prop.get("visibleWhen")
        controller = str(predicate.get("field")) if isinstance(predicate, dict) else None
        controlling = properties.get(controller) if controller is not None else None
        if controlling is not None and (controlling.get("type") == "array" or chips_single_pick(controlling)):
            raise ChannelInputError(
                f"form property {name!r}: visibleWhen names {controller!r}, whose value is a list; WhatsApp compares "
                "a text, a number or a yes/no alone"
            )


def earlier_ref(name: str, names: dict[str, str], number_refs: Mapping[str, str]) -> str:
    """The reference an earlier screen's value is read by: its own among ``number_refs``, else its carrier."""
    return number_refs.get(name) or f"${{data.{names[name]}__val}}"


def _controller_ref(
    field: str,
    suffix: str,
    this_fields: list[str],
    earlier_fields: list[str],
    names: dict[str, str],
    number_refs: Mapping[str, str],
) -> str | None:
    """The ``${…}`` reference to a controlling field's value, or ``None`` when it is unreadable here.

    A controller rendered on this screen is read live as ``${form.<name><suffix>}`` (the suffix
    names the controller's own matching variant); one collected on an earlier screen is read by
    :func:`earlier_ref` (a single value, so no suffix). ``None`` means the
    controller is on neither — the dependent cannot be gated here and renders unconditionally (the
    answer facet still enforces its visibility).
    """
    if field in this_fields:
        return f"${{form.{names[field]}{suffix}}}"
    if field in earlier_fields:
        return earlier_ref(field, names, number_refs)
    return None


def _screen_cases(
    this_fields: list[str],
    earlier_fields: list[str],
    properties: dict[str, Any],
    names: dict[str, str],
    number_refs: Mapping[str, str],
) -> dict[str, list[tuple[str, list[_Condition]]]]:
    """Every field's render variants on a screen, each condition with the predicate it checks.

    The one derivation behind :func:`screen_field_variants` (the drawn ``If`` expressions) and
    :func:`split_answer_cases` (the predicates the data endpoint evaluates to pick the shown case).
    A field stands under its controlling field's conditions first, whichever screen up to this one that
    field is on.
    """
    readable = {*this_fields, *earlier_fields}

    def resolve(name: str, dependents: tuple[str, ...] = ()) -> list[tuple[str, list[_Condition]]]:
        # ``dependents`` are the fields whose conditions are being read through ``name``: the condition of
        # one of them is among theirs already.
        predicate = properties[name].get("visibleWhen")
        controller = predicate.get("field") if isinstance(predicate, dict) else None
        if name in dependents or not isinstance(predicate, dict) or not isinstance(controller, str):
            return [("", [])]
        controller_variants = resolve(controller, (*dependents, name)) if controller in readable else [("", [])]
        values = _named_values(predicate)
        if values:
            tests = [
                (
                    f"{{ref}} == ${{{{data.{_compared_key(names[name], index)}}}}}",
                    {"field": controller, "equals": value},
                )
                for index, value in enumerate(values)
            ]
            suffixes = [f"__{index}" for index in range(len(values))] if len(values) > 1 else [""]
        elif "in" in predicate:
            raise ChannelInputError(f"form property {name!r}: visibleWhen 'in' names no value")
        elif controller in properties and _holds_tick(properties[controller]):
            # A tick box always holds an answer, so only its own conditions are left.
            return controller_variants
        else:
            filled = "({ref} >= 0) || ({ref} < 0)" if controller in number_refs else "{ref} != ''"
            tests = [(filled, {"field": controller, "notEmpty": True})]
            suffixes = [""]
        variants: list[tuple[str, list[_Condition]]] = []
        for controller_suffix, controller_conditions in controller_variants:
            ref = _controller_ref(controller, controller_suffix, this_fields, earlier_fields, names, number_refs)
            if ref is None:
                variants.append((controller_suffix, controller_conditions))
                continue
            for suffix, (comparison, test) in zip(suffixes, tests, strict=True):
                condition = (comparison.format(ref=ref), test)
                variants.append((controller_suffix + suffix, [*controller_conditions, condition]))
        _guard_nesting(name, variants)
        return variants

    cases = {name: resolve(name) for name in this_fields}
    for name, variants in cases.items():
        _guard_split_value_type(name, properties[name], len(variants))
    return cases


def _holds_tick(prop: dict[str, Any]) -> bool:
    # Whether a field's control is an ``OptIn``, whose value is a boolean from the start.
    return prop.get("type") == "boolean" and not draws_boolean_radio(prop)


def screen_field_variants(
    this_fields: list[str],
    earlier_fields: list[str],
    properties: dict[str, Any],
    names: dict[str, str],
    number_refs: Mapping[str, str] | None = None,
) -> dict[str, list[_Variant]]:
    """The render variants of every field on a screen, keyed by schema property name.

    ``number_refs`` holds the reference of each field the screen reads from a number keypad itself, none when absent;
    Meta refuses such a number beside the empty text, so ``notEmpty`` asks for any number at all.

    A field with no ``visibleWhen``, or one whose controller is unreadable here, has the single
    unconditional variant ``("", [])``. A field shown when a controller equals ONE value (``equals``,
    a single-entry ``in``) or is non-empty (``notEmpty``) keeps one variant with an empty suffix and
    one ``If`` condition. A field shown for SEVERAL values (a multi-entry ``in``) splits into one
    variant per value, each with the ``__<index>`` suffix of its place in the list and its own equality
    condition — Meta's ``||`` refuses a disjunction of equality comparisons, so the disjunction is
    expressed as sibling ``If`` branches instead. The dependent inherits each of the controller's
    variants (its conditions prepended), on this screen or an earlier one, so a dependency chain
    renders as nested ``If`` under the matching case. ``notEmpty`` over a tick box adds no condition.
    """
    cases = _screen_cases(this_fields, earlier_fields, properties, names, number_refs or {})
    return {
        name: [(suffix, [expression for expression, _ in conditions]) for suffix, conditions in variants]
        for name, variants in cases.items()
    }


def split_answer_cases(
    this_fields: list[str], earlier_fields: list[str], properties: dict[str, Any], names: dict[str, str]
) -> dict[str, list[tuple[str, list[dict[str, Any]]]]]:
    """The per-case controls of every field on a screen drawn as several, keyed by schema property name.

    Each case is its control's component name and the single-valued ``visibleWhen`` predicates that
    must all hold for it to show — the same conditions its ``If`` nodes draw, outermost first. A
    field drawn as one control (no suffix) is absent.
    """
    cases = _screen_cases(this_fields, earlier_fields, properties, names, {})
    return {
        name: [(names[name] + suffix, [test for _, test in conditions]) for suffix, conditions in variants]
        for name, variants in cases.items()
        if is_split(variants)
    }


def is_split(variants: Sequence[tuple[str, Any]]) -> bool:
    """Whether a field's variants draw it as several per-case controls (each under a suffixed name)."""
    return any(suffix for suffix, _ in variants)


def form_split_cases(
    properties: dict[str, Any], names: dict[str, str], fields_by_screen: list[list[str]]
) -> dict[str, list[tuple[str, list[dict[str, Any]]]]]:
    """The per-case controls (:func:`split_answer_cases`) of every field the screens draw as several."""
    cases: dict[str, list[tuple[str, list[dict[str, Any]]]]] = {}
    earlier: list[str] = []
    for this_fields in fields_by_screen:
        cases.update(split_answer_cases(this_fields, earlier, properties, names))
        earlier = [*earlier, *this_fields]
    return cases


def review_key(cname: str, word: str, properties: Mapping[str, Any]) -> str:
    """The key a review screen's ``data`` carries the ``word`` of the field drawn as ``cname`` under.

    No other key of the form is spelled like it: it ends with an underscore, which the name of a per-case control
    never does, and takes one more while a property has its name.
    """
    key = f"{cname}__{word}_"
    while key in properties:
        key += "_"
    return key


def shown_carrier(cname: str, properties: Mapping[str, Any]) -> str:
    """The key a review screen's ``data`` says under whether the per-case field drawn as ``cname`` was shown."""
    return review_key(cname, "shown", properties)


def form_case_names(properties: dict[str, Any], names: dict[str, str], fields_by_screen: list[list[str]]) -> list[str]:
    """The component name of every per-case control the form draws, across its screens."""
    cases = form_split_cases(properties, names, fields_by_screen)
    return [case_name for field_cases in cases.values() for case_name, _ in field_cases]


def form_splits_fields(properties: dict[str, Any], names: dict[str, str], fields_by_screen: list[list[str]]) -> bool:
    """Whether any screen of the form draws a field as several per-case controls."""
    return bool(form_case_names(properties, names, fields_by_screen))


def _guard_nesting(name: str, variants: list[tuple[str, list[_Condition]]]) -> None:
    """Refuse a dependency chain past Meta's nesting cap."""
    for _, conditions in variants:
        if len(conditions) > _MAX_IF_NESTING:
            raise ChannelInputError(
                f"form property {name!r}: visibleWhen dependency chain is {len(conditions)} deep; Meta nests "
                f"at most {_MAX_IF_NESTING} If components"
            )


def _guard_split_value_type(name: str, prop: dict[str, Any], case_count: int) -> None:
    """Refuse a ``boolean``, ``array`` or chips field drawn as several per-case controls.

    A multi-value ``visibleWhen`` is supported on string-valued conditional fields only on this
    channel; an OptIn, CheckboxGroup or ChipsSelector shown for several values of its controller is
    refused loudly.
    """
    if case_count <= 1:
        return
    prop_type = prop.get("type")
    if prop_type in ("boolean", "array") or chips_single_pick(prop):
        kind = "chips" if chips_single_pick(prop) else prop_type
        raise ChannelInputError(
            f"form property {name!r}: a {kind} field shown for several values of its controller is not "
            "renderable on WhatsApp (only string-valued conditional fields support a multi-value visibleWhen here)"
        )


def emit_field_variants(
    component: dict[str, Any], variants: list[_Variant], captions: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """A control's render nodes: one per variant, the control (uniquely renamed) under its nested ``If``s.

    An unconditional single variant returns the control itself. A conditional variant wraps the
    control — renamed with the variant suffix when it is one of several — in an ``If`` per condition,
    outermost first, so the controller's own condition encloses the dependent's. The ``captions`` (a
    field's second line on a control that cannot hold ``helper-text``) ride immediately after the
    control inside the SAME wrapper, so they show and hide with the control; their text is identical
    across variants (the control's name is suffixed, a caption is not).
    """
    nodes: list[dict[str, Any]] = []
    for suffix, conditions in variants:
        control = component if suffix == "" else {**copy.deepcopy(component), "name": component["name"] + suffix}
        group = [control, *(copy.deepcopy(caption) for caption in captions)]
        for condition in reversed(conditions):
            group = [{"type": "If", "condition": condition, "then": group}]
        nodes.extend(group)
    return nodes


def form_ref(name: str, variants: list[_Variant], names: dict[str, str]) -> str:
    """The ``${form.<name>}`` reference carrying a field drawn as one control.

    A field drawn as several per-case controls has no one reference to its answer: its cases ride a
    ``data_exchange`` payload one plain reference each (:func:`answer_refs`) and the data endpoint
    reads the shown one, so a form with such a field is always endpoint-driven and never reaches a
    static ``navigate``/``complete`` payload. Raises ``ValueError`` when handed one.
    """
    if is_split(variants):
        raise ValueError(f"form property {name!r} is drawn per case; its answer is read by the data endpoint")
    return f"${{form.{names[name]}}}"


def answer_refs(name: str, variants: list[_Variant], names: dict[str, str]) -> dict[str, str]:
    """The ``data_exchange`` payload entries carrying a field's answer, each one plain ``${form.…}`` reference.

    A field drawn as one control rides under its schema name. A field drawn as several per-case
    controls rides one entry per case, keyed by the case's component name — never one expression over
    several references — and the data endpoint keeps the entry of the case whose conditions hold
    (:func:`split_answer_cases`) under the field's schema name.
    """
    if not is_split(variants):
        return {name: form_ref(name, variants, names)}
    return {f"{names[name]}{suffix}": f"${{form.{names[name]}{suffix}}}" for suffix, _ in variants}
