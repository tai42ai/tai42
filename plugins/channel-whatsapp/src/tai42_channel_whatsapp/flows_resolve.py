"""Resolving a form's page layout, its range-pair merges and its display slots' data.

A form's screens come from its ``pages`` (absent → one screen carrying every
property in schema order), each screen drawing its page's elements in :func:`form_element_order`;
the range-pair merge map says which ``rangeStart`` date
pairs draw as a single range control; the slot map names each display slot's
screen-``data`` key and the slot start data its value before any reaction, a value the
published Flow's key leaves out (:func:`pages_without_slot_content`); the image readers
name the image slots and strip the pictures from what the data endpoint reads. The
Flow-JSON builder, the per-send data builder and the data endpoint read this shared
geometry, so a pair's merge decision, a screen's element order and a slot's data key and
start value are identical on every surface.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from tai42_contract.channels import ChannelInputError
from tai42_kit.interactions import TIME_OF_KEY, display_blocks_of, element_drawing_order, field_names_of

from tai42_channel_whatsapp.flows_components import display_content_member, range_pairs, sanitize_name

# The default top-bar title of the page-less form's single screen, shown when the
# caller passes no ``form_title``. A form ask carries no domain-specific chrome.
_SCREEN_TITLE = "Form"


def resolve_pages(
    properties: dict[str, Any],
    pages: list[dict[str, Any]] | None,
    option_fields: set[str],
    form_title: str | None = None,
    form_submit: str | None = None,
) -> tuple[list[dict[str, Any]], list[list[str]]]:
    """The resolved page list and each page's field names, in :func:`form_element_order`.

    Defaults to one screen carrying every property in schema order, its top-bar ``title`` the
    caller's ``form_title`` when set (else the generic :data:`_SCREEN_TITLE`) and its terminal
    ``button_label`` the caller's ``form_submit`` when set (else the footer's generic default). A
    form WITH ``pages`` shows each step's own page ``title`` and ``button_label``, so ``form_title``
    and ``form_submit`` apply only to the page-less default. Each page's names are its field
    elements in :func:`form_element_order`, the one order the screens, the per-send data, the
    footers and the data endpoint read; ``option_fields`` (the send's option-bearing fields) takes part in which
    ``rangeStart`` pairs merge (:func:`form_range_merges`). Raises ``ChannelInputError`` for a page
    that names a property the schema does not declare.
    """
    resolved_pages = pages or [
        {
            "title": form_title or _SCREEN_TITLE,
            "elements": [{"kind": "field", "name": name} for name in properties],
            **({"button_label": form_submit} if form_submit is not None else {}),
        }
    ]
    fields_by_screen: list[list[str]] = []
    for page in resolved_pages:
        page_fields = field_names_of(page["elements"])
        for field in page_fields:
            if field not in properties:
                raise ChannelInputError(f"form page names unknown property {field!r}")
        fields_by_screen.append(field_names_of(element_drawing_order(page["elements"], properties)))
    merges = form_range_merges(properties, resolved_pages, fields_by_screen, option_fields)
    return resolved_pages, [
        field_names_of(form_element_order(page["elements"], properties, merges)) for page in resolved_pages
    ]


def form_drawing_order(names: list[str], properties: dict[str, Any], merges: dict[str, str]) -> list[str]:
    """``names`` in the order a Flow draws them: :func:`form_element_order` over their field elements."""
    elements = [{"kind": "field", "name": name} for name in names]
    return field_names_of(form_element_order(elements, properties, merges))


def form_element_order[E: Mapping[str, Any]](
    elements: Sequence[E], properties: dict[str, Any], merges: dict[str, str]
) -> list[E]:
    """A page's ``elements`` in the order a Flow draws them, given the form's ``END -> START`` merge map.

    :func:`~tai42_kit.interactions.element_drawing_order` (each ``timeOf`` time right after its
    date, every other element in its place), then each merged range END field, with the times right
    after it, moved to right after its START and the START's own times: the pair draws as one picker
    at the START, so the END's time follows the START's time instead of sitting where the END was
    declared. A display element between the START and the END keeps its place, so it draws after
    the merged picker.
    """

    def name_of(element: E) -> str | None:
        return str(element["name"]) if element.get("kind") == "field" else None

    def is_time_of(element: E, date_name: str) -> bool:
        prop = properties.get(name_of(element) or "")
        return isinstance(prop, dict) and prop.get(TIME_OF_KEY) == date_name

    def block(ordered: list[E], head: str) -> list[E]:
        index = next(at for at, element in enumerate(ordered) if name_of(element) == head)
        end = index + 1
        while end < len(ordered) and is_time_of(ordered[end], head):
            end += 1
        return ordered[index:end]

    result = element_drawing_order(elements, properties)
    for end_name, start_name in merges.items():
        names = {name_of(element) for element in result}
        if end_name not in names or start_name not in names:
            continue
        moving = block(result, end_name)
        moved = {id(element) for element in moving}
        result = [element for element in result if id(element) not in moved]
        start_block = block(result, start_name)
        at = result.index(start_block[0]) + len(start_block)
        result[at:at] = moving
    return result


def form_range_merges(
    properties: dict[str, Any],
    resolved_pages: list[dict[str, Any]],
    fields_by_screen: list[list[str]],
    option_fields: set[str],
) -> dict[str, str]:
    """The ``END name -> START name`` merge map for every ``rangeStart`` pair drawn as one control.

    The union of :func:`range_pairs` over every screen's fields — the ONE authority the screen
    builder, the per-send data, the footers and the inbound decode all read, so a pair's merge
    decision is identical everywhere. A form carrying a ``review`` page (whose generic readback reads
    each field's scalar ``__val``) merges no pair, so a merged range object never reaches a text line.
    """
    has_review_page = any(isinstance(page, dict) and page.get("kind") == "review" for page in resolved_pages)
    merges: dict[str, str] = {}
    for this_fields in fields_by_screen:
        merges.update(range_pairs(this_fields, properties, option_fields, has_review_page))
    return merges


def _slotted_blocks(pages: list[dict[str, Any]] | None) -> Iterator[tuple[str, dict[str, Any]]]:
    # Each display block on ``pages`` that declares a ``slot``, with its slot name, in page order.
    for page in pages or []:
        for block in display_blocks_of(page["elements"]):
            slot = block.get("slot")
            if isinstance(slot, str):
                yield slot, block


def slot_datanames(pages: list[dict[str, Any]] | None) -> dict[str, str]:
    """Map each declared display ``slot`` to a unique identifier-safe screen-``data`` key.

    A slotted display block reads ``${data.<key>}``, starting at :func:`slot_start_data`'s value; a
    reaction's ``display`` update replaces it through the data endpoint. Slot names are unique across
    a form (the contract enforces it); each is sanitised to Meta's identifier grammar and
    disambiguated deterministically on a sanitisation collision, so the renderer and the data
    endpoint recompute an identical map.
    """
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for slot, _ in _slotted_blocks(pages):
        if slot in mapping:
            continue
        base = f"slot_{sanitize_name(slot)}"
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        mapping[slot] = candidate
    return mapping


def slot_keys(pages: list[dict[str, Any]], datanames: dict[str, str]) -> list[str]:
    """The screen-``data`` keys of the slots declared on ``pages``, in page order.

    ``datanames`` is the whole form's :func:`slot_datanames` map, so a key is the same whichever
    pages are read.
    """
    return [datanames[slot] for slot, _ in _slotted_blocks(pages)]


def slot_start_data(pages: list[dict[str, Any]], datanames: dict[str, str]) -> dict[str, str]:
    """The screen data each slot declared on ``pages`` starts with, keyed by its ``data`` key.

    A slot starts as its block's own content — ``src`` for an image, ``text`` for a heading or
    body — and as the empty string when the block carries none. ``datanames`` is the whole form's
    :func:`slot_datanames` map.
    """
    return {datanames[slot]: block.get(display_content_member(block)) or "" for slot, block in _slotted_blocks(pages)}


def pages_without_slot_content(pages: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """A copy of ``pages`` with each slotted block's own content removed (``None`` stays ``None``).

    What remains is what the published Flow and the data endpoint read of the pages: a slotted
    block's content is :func:`slot_start_data`, which rides the per-send data, never the Flow.
    """
    stripped = copy.deepcopy(pages)
    for _, block in _slotted_blocks(stripped):
        block.pop(display_content_member(block), None)
    return stripped


def image_slots(pages: list[dict[str, Any]] | None) -> set[str]:
    """The slot names of the image blocks declared on ``pages``."""
    return {slot for slot, block in _slotted_blocks(pages) if block.get("kind") == "image"}


def pages_without_picture_content(pages: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """A copy of ``pages`` with every image block's ``src`` removed (``None`` stays ``None``).

    The data endpoint reads a form's geometry and slot names, never its pictures, so the records it
    reads carry none.
    """
    stripped = copy.deepcopy(pages)
    for page in stripped or []:
        for block in display_blocks_of(page["elements"]):
            if block.get("kind") == "image":
                block.pop("src", None)
    return stripped
