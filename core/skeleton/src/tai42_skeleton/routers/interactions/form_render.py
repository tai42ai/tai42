"""Server-side rendering of a channel-delivered form question into an escaped HTML page.

The one HTML fallback surface a channel-delivered form is answered on. Each page draws its elements
in their declared order — a field as its control (:mod:`.form_controls`), a display block
(heading/body/image) as its markup — plus a review/summary step and conditional show/hide driven
by each field's ``visibleWhen`` predicate. Where a surface cannot draw a thing it DEGRADES by a
documented rule, never silently: an image with no static source shows its alt text. A
``rangeStart`` pair IS the platform's date range: where it is drawable as one (both ends on the
page, both ``format: date``, the same ``visibleWhen``, and no other field's ``visibleWhen`` names
either end) it draws as ONE grouped control at the START's place; otherwise it draws as two
ordinary date fields (a documented degrade). A ``timeOf`` time draws right after its date (the
shared drawing order): inside the group, under its date, when the pair is drawn as one. The answer
is always the plain date and time strings — nothing is recombined.

The page's own chrome carries the caller's words where set, off the per-send ``wording`` catalogue:
``wording.form.title`` is the page title and heading (else "Respond"), each page's primary button
reads its ``button_label`` (a page-less form's submit button reads ``wording.form.submit``, else
"Next"/"Submit"), and ``wording.form.back`` labels the Back button (else "Back"). The step progress
and empty-review lines (``wording.form.step_progress`` / ``wording.form.review_empty``, not drawn
when absent), the submitted and already-answered copy (``wording.answer_page.submitted`` /
``wording.answer_page.done``, else the page's own) and the conversation's replies the page may show
ride escaped ``data-*`` attributes the constant submit script reads.
"""

from __future__ import annotations

import html
import json
from typing import Any

from tai42_contract.conversations import ResolvedReplyTexts
from tai42_kit.interactions.form_vocabulary import drawing_order, element_drawing_order, field_names_of

from tai42_skeleton.interactions.form_schema import channel_form_fields, paired_time

from .form_controls import FormRenderError, date_range_group, render_field
from .form_script import FORM_SUBMIT_SCRIPT
from .form_shape_attrs import attr_value, field_words, route_words


def _page_times(start: str, end: str, names: list[str], properties: dict[str, Any]) -> dict[str, str]:
    # Each end of a pair mapped to its ``timeOf`` time, for the ends whose time is on this page.
    times: dict[str, str] = {}
    for date_name in (start, end):
        time_name = paired_time(date_name, properties)
        if time_name is not None and time_name in names:
            times[date_name] = time_name
    return times


def _drawable_date_ranges(names: list[str], field_by_name: dict[str, tuple[dict[str, Any], bool]]) -> dict[str, str]:
    # The ``rangeStart`` pairs drawable as ONE control among ``names`` (the fields on one page),
    # mapped START name -> END name. A pair draws as one only when: both ends are on this page;
    # both are ``format: date``; they carry the SAME ``visibleWhen`` (both absent or deep-equal);
    # and no OTHER field on the page has a ``visibleWhen`` naming either end (else a sibling's
    # conditional would reference a control the merge dissolves, so the pair stays two fields). Any
    # pair failing a condition is omitted here and drawn as two ordinary date fields.
    name_set = set(names)
    merged: dict[str, str] = {}
    for end in names:
        end_prop = field_by_name[end][0]
        start = end_prop.get("rangeStart")
        if not isinstance(start, str) or start not in name_set:
            continue
        start_prop = field_by_name[start][0]
        if end_prop.get("format") != "date" or start_prop.get("format") != "date":
            continue
        if end_prop.get("visibleWhen") != start_prop.get("visibleWhen"):
            continue
        blocked = False
        for other in names:
            if other in (start, end):
                continue
            other_vw = field_by_name[other][0].get("visibleWhen")
            if isinstance(other_vw, dict) and other_vw.get("field") in (start, end):
                blocked = True
                break
        if not blocked:
            merged[start] = end
    return merged


def _render_display(block: dict[str, Any]) -> str:
    """Render one ordered display block (heading/body/image) into escaped HTML.

    An image with a static ``src`` renders an ``<img>`` (its ``alt`` the text a surface that
    cannot draw it shows); a slotted image with no static source DEGRADES to its alt text, never
    a broken image. A ``slot`` rides a ``data-slot`` attribute (the live channel fills it; the
    static page shows the given/empty content); a slotted image's element also carries
    ``data-slot-kind="image"``, so the page script draws a reaction's value as its picture,
    and a slotted text block's own text rides ``data-slot-text``, so a ``null`` value shows it
    again.
    """
    kind = block.get("kind")
    slot = block.get("slot")
    slot_attr = f' data-slot="{attr_value(slot)}"' if isinstance(slot, str) else ""
    if kind == "image":
        if slot_attr:
            slot_attr += ' data-slot-kind="image"'
        src = block.get("src")
        alt = str(block.get("alt") or "")
        if src:
            return f'<img{slot_attr} src="{attr_value(src)}" alt="{attr_value(alt)}">'
        return f'<p{slot_attr} class="display-alt">{html.escape(alt)}</p>'
    text = str(block.get("text") or "")
    if slot_attr and text:
        slot_attr += f' data-slot-text="{attr_value(text)}"'
    if kind == "heading":
        return f"<h3{slot_attr}>{html.escape(text)}</h3>"
    return f'<p{slot_attr} class="display-body">{html.escape(text)}</p>'


def _field_row(name: str, prop: dict[str, Any], inner: str) -> str:
    # Wrap one field in a row carrying its ``visibleWhen`` predicate (when any), so the submit
    # script shows/hides it on the submitted values and drops a hidden field from the answer.
    predicate = prop.get("visibleWhen")
    vw_attr = f' data-visible-when="{attr_value(json.dumps(predicate))}"' if isinstance(predicate, dict) else ""
    return f'<div class="field" data-field-row="{attr_value(name)}"{vw_attr}>{inner}</div>'


def _reactions_attr(reactions: Any) -> str:
    """The ``data-reactions`` attribute for the form when it declares at least one trigger, else ``""``.

    Carries the three event triggers the submit script reads — the fields whose change fires
    a reaction, the pages (by title) whose advance fires one, and whether submission is
    checked by one — so the script posts an on-change / page-advance / submit round-trip to
    the ticket react door and applies the returned update. A static form (no reactions, or a
    reactions block with no trigger) carries no attribute and posts nothing.
    """
    if not isinstance(reactions, dict):
        return ""
    trig = {
        "field_changed": [str(f) for f in reactions.get("field_changed") or []],
        "page_advanced": [str(p) for p in reactions.get("page_advanced") or []],
        "submitted": bool(reactions.get("submitted")),
    }
    if not (trig["field_changed"] or trig["page_advanced"] or trig["submitted"]):
        return ""
    return f' data-reactions="{attr_value(json.dumps(trig))}"'


def _render_steps_body(
    pages: Any,
    fields: list[tuple[str, dict[str, Any], bool]],
    field_by_name: dict[str, tuple[dict[str, Any], bool]],
    values: dict[str, Any],
    options_map: dict[str, Any],
    submit_label: str | None,
    field_wording: dict[str, Any],
    texts: ResolvedReplyTexts,
) -> str:
    """The form's ``<section class="step">`` body: one step per page (or one for a page-less form).

    Each page draws its elements in the shared drawing order (each ``timeOf`` time right after its
    date, every other element in its declared place): a display block as its markup, a field as its
    own row — a drawable ``rangeStart`` pair as one grouped fieldset at the START's place, holding
    the ends' times (the END's and the grouped times' own rows skipped). The page's primary-button
    label rides a ``data-button-label`` attribute; a review page carries no field, so it draws its
    display elements and then the generic readback target. A page-less form draws ONE step of field
    elements over every property in drawing order, whose terminal button reads ``submit_label``
    (``wording.form.submit``) when set. A select field's empty-state prompt reads the caller's
    ``wording.form.fields[name].choice_label`` and every control carries the rest of its field
    words (``field_wording``, see :func:`.form_controls.render_field`).
    """
    properties = {name: prop for name, (prop, _required) in field_by_name.items()}

    def control(name: str) -> str:
        prop, is_required = field_by_name[name]
        return render_field(
            name,
            prop,
            is_required,
            value=values.get(name),
            options=options_map.get(name),
            words=field_words(field_wording, name),
            properties=properties,
            texts=texts,
        )

    def render_elements(elements: list[dict[str, Any]]) -> str:
        ordered = element_drawing_order(elements, properties)
        names = field_names_of(ordered)
        merged = _drawable_date_ranges(names, field_by_name)
        grouped_times = {start: _page_times(start, end, names, properties) for start, end in merged.items()}
        # A group stands at its START, and any of its other members may be declared before it.
        skipped = {*merged.values(), *(time for times in grouped_times.values() for time in times.values())}
        rendered: list[str] = []
        for element in ordered:
            if element.get("kind") != "field":
                rendered.append(_render_display(element))
                continue
            name = str(element["name"])
            if name in skipped:
                continue
            if name in merged:
                drawn_times = {date_name: control(time_name) for date_name, time_name in grouped_times[name].items()}
                group = date_range_group(name, merged[name], field_by_name, values, field_wording, drawn_times, texts)
                rendered.append(_field_row(name, field_by_name[name][0], group))
            else:
                rendered.append(_field_row(name, field_by_name[name][0], control(name)))
        return "\n".join(rendered)

    if not pages:
        rows = render_elements([{"kind": "field", "name": name} for name, _prop, _req in fields])
        # The page-less form draws one step whose terminal (submit) button reads the caller's
        # ``wording.form.submit`` when set; the constant script's ``show`` draws it, else "Submit".
        bl_attr = f' data-button-label="{attr_value(submit_label)}"' if submit_label else ""
        return f'<section class="step" dir="auto" data-step="0"{bl_attr}>\n{rows}\n</section>'
    steps_html = []
    for index, page in enumerate(pages):
        raw_title = str(page.get("title") or "")
        hidden = "" if index == 0 else " hidden"
        # The page's primary button (the one that advances or submits) reads its ``button_label``
        # when set; the submit script's ``show`` draws it on the shown step, else "Next"/"Submit".
        button_label = page.get("button_label")
        bl_attr = f' data-button-label="{attr_value(button_label)}"' if button_label else ""
        inner = render_elements(page["elements"])
        if page.get("kind") == "review":
            # A review page's readback is filled by the submit script from the entered values.
            inner = f'{inner}\n<dl data-readback dir="auto"></dl>'
        steps_html.append(
            f'<section class="step" dir="auto" data-step="{index}" '
            f'data-page-title="{attr_value(raw_title)}"{bl_attr}{hidden}>\n'
            f'<h2 tabindex="-1">{html.escape(raw_title)}</h2>\n{inner}\n</section>'
        )
    return "\n".join(steps_html)


def _text_attrs(wording: dict[str, Any], texts: ResolvedReplyTexts) -> str:
    # What the constant submit script shows, as escaped ``data-*`` attributes it copies to ``textContent``;
    # a line nobody worded has none, a text its marks leave empty an empty one. A line the door gives a reason
    # for has a second text, ``-told``, whose ``{reason}`` the script fills: a route's own text serves both,
    # and beside the built-in ones the door's own reason is shown.
    form = wording.get("form") or {}
    answer_page = wording.get("answer_page") or {}
    submitted = answer_page.get("submitted") or {}
    done = answer_page.get("done") or {}
    # Each token is given back as itself, for the script to fill.
    update_failed = texts.text("form_update_failed", reason="{reason}")
    sentences = {
        "text-step_progress": form.get("step_progress"),
        "text-review_empty": form.get("review_empty"),
        "text-refused": texts.text("form_refused", fields=""),
        "text-refused-told": texts.text("answer_rejected", reason="{reason}"),
        "text-closed": texts.text("question_closed"),
        "text-update_failed": update_failed,
        "text-update_failed-told": update_failed if route_words(texts, "form_update_failed") else "{reason}",
        "text-failed": texts.text("form_submit_failed"),
        "text-network_error": texts.text("network_error"),
        "submitted-heading": submitted.get("heading") or "Done",
        "submitted-text": submitted.get("text") or "Your response has been submitted.",
        "done-heading": done.get("heading") or "Done",
        "done-text": done.get("text") or texts.text("question_already_answered"),
    }
    return "".join(
        f' data-{name}="{attr_value(sentence)}"' for name, sentence in sentences.items() if sentence is not None
    )


def _render_form_page(format_payload: dict[str, Any] | None, texts: ResolvedReplyTexts) -> str:
    """Render the schema-driven HTML form for a channel-delivered form question.

    Uses the SAME subset walk (``channel_form_fields``) that ``ask`` enforces at ask time.
    Per-send ``data`` prefills known values and renders per-send option lists; ``pages`` split
    the fields into ordered steps (Back/Next/Submit, one visible at a time), each drawing its
    elements in order, a REVIEW page showing a generic readback of the entered values, and
    conditional show/hide per field. The form carries ``novalidate``: its submit script runs every
    check itself (a missing required value shows the caller's ``required`` sentence, else the
    route's, else the browser's own prompt), so a broken shape shows the field's sentence rather than the
    browser's words. A schema outside the subset raises ``FormRenderError``; the GET door maps that
    to a loud 500 (the server-bug backstop for a record that bypassed ``ask``).
    """
    payload = format_payload or {}
    schema = payload.get("schema")
    try:
        fields = channel_form_fields(schema)
    except ValueError as exc:
        raise FormRenderError(str(exc)) from exc
    reactions_attr = _reactions_attr(payload.get("reactions"))
    data = payload.get("data") or {}
    values = data.get("values") or {}
    options_map = data.get("options") or {}
    field_by_name = {name: (prop, is_required) for name, prop, is_required in fields}
    # The review readback lists the fields in the drawing order, each time after its date.
    titles = {name: str(prop.get("title") or name) for name, prop, _ in fields}
    labels = {name: titles[name] for name in drawing_order(list(titles), {name: prop for name, prop, _ in fields})}
    # The caller's per-send words ride the ``wording`` catalogue in the stored payload. Its ``form``
    # chapter carries the page's chrome (title/back/the page-less submit label) and the per-field words;
    # its ``answer_page`` chapter the copy of the page's end states.
    wording = payload.get("wording") or {}
    form = wording.get("form") or {}
    body = _render_steps_body(
        payload.get("pages"),
        fields,
        field_by_name,
        values,
        options_map,
        form.get("submit"),
        form.get("fields") or {},
        texts,
    )
    labels_attr = attr_value(json.dumps(labels))
    form_title = form.get("title")
    heading = html.escape(str(form_title)) if form_title else "Respond"
    back_label = form.get("back")
    # The page's own word decides no direction: the row takes it from the form's words.
    back_button = f">{html.escape(str(back_label))}" if back_label else ' dir="ltr">Back'
    text_attrs = _text_attrs(wording, texts)
    return (
        "<!doctype html>\n"
        f'<html><head><meta charset="utf-8"><title>{heading}</title>\n'
        "<style>body{font-family:system-ui,sans-serif;margin:3rem;max-width:40rem}"
        "label{display:block;margin:1rem 0}label.choice{display:block;margin:.3rem 0}"
        "input,select,textarea{font-size:1rem;margin-top:.3rem}"
        "small.choice-desc{display:block;font-size:.85rem;color:#666}"
        "fieldset{margin:1rem 0;border:1px solid #ccc;padding:.5rem 1rem}"
        "fieldset.chips{border:0;padding:0;margin:1rem 0}"
        "fieldset.chips label.chip{display:inline-block;margin-top:.3rem;margin-inline-end:.4rem;padding:.35rem .8rem;"
        "border:1px solid #888;border-radius:1rem;cursor:pointer}"
        "fieldset.chips label.chip input{position:absolute;width:1px;height:1px;opacity:0}"
        "fieldset.chips label.chip:has(:checked){background:#0b57d0;color:#fff;border-color:#0b57d0}"
        "fieldset.chips label.chip:has(:checked) small.choice-desc{color:inherit}"
        "fieldset.daterange .range-end{display:inline-block;vertical-align:top;margin:0;margin-inline-end:1rem}"
        "fieldset.daterange .range-end label{margin:.3rem 0}"
        "small.hint{display:block;color:#555;margin-top:.2rem;font-size:.85rem}"
        "h2{font-size:1.1rem;margin-top:1.5rem}h3{font-size:1rem;margin:1rem 0 .3rem}"
        "dl{margin:1rem 0}dt{font-weight:600;margin-top:.6rem}dd{margin:0 0 .3rem}"
        "img{max-width:100%}"
        "button{font-size:1rem;padding:.6rem 1.4rem;margin-top:1rem;margin-inline-end:.5rem}"
        "#err{color:#b00020;margin-top:1rem}.field-error{color:#b00020;margin:.3rem 0}</style></head><body>\n"
        f'<h1 dir="auto">{heading}</h1>\n'
        f'<form id="askform" novalidate data-labels="{labels_attr}"{reactions_attr}{text_attrs}>\n'
        f"{body}\n"
        '<div id="err" role="alert" dir="auto"></div>\n'
        '<div class="nav" dir="auto">\n'
        f'<button type="button" data-nav="back" hidden{back_button}</button>\n'
        '<button type="button" data-nav="next" hidden>Next</button>\n'
        '<button type="submit" data-nav="submit">Submit</button>\n'
        "</div>\n"
        "</form>\n"
        f"{FORM_SUBMIT_SCRIPT}"
        "</body></html>\n"
    )
