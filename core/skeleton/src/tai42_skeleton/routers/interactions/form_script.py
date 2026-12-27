"""The form page's browser runtime: the one constant submit script the form page carries.

It drives the stepped pages (one ``.step`` section shown at a time, the caller's progress line above
it, Back/Next, Submit only on the last step — a single-step form hides Back/Next; Enter in a field
is the shown step's primary button), collects every shown field across all steps (coercing numbers,
booleans, radio choices and multi-select / list fields, omitting empty optional fields; a whole
number past the browser's number type keeps its digits), shows/hides each conditional field by its
``visibleWhen`` predicate read on the shown fields alone (a hidden field is dropped from the
answer), bounds each range END's date picker by its shown START's date, fills a review step's
readback from the entered values, and best-effort-rejects an unavailable date before POSTing the
union as ``{"answer": {...}}`` JSON to THIS same callback URL. Before a step advances or the form
submits it checks every visible control's declared shape (:mod:`.form_script_shapes`) and pins the
field's sentence (the caller's ``data-invalid``, else the platform's ``data-msg-<kind>``) under its
row, keeping the visitor on the step. On 200 it swaps to the submitted state, or to the
already-answered one when another answer stands; on 400 it pins the refused field's sentence (the
caller's ``data-required`` / ``data-invalid``, else the door's own) under the field the door names
and lets the visitor retry; on 404 or 409 it says that the question is closed.

When the form declares reactions (``data-reactions`` on the form), it also runs the on-change
reaction round-trip: a change to a declared field, an advance from a declared page, or submit (when
the form declares a submitted check) POSTs ``{"event": {kind, field?|page?}, "values": {...}}`` to
the ``/react`` sibling of this callback URL (the ticket react door — the ticket stays in the
address) and applies the returned form update — setting values (a ``null`` empties its control),
replacing an option-bearing field's choice list (:mod:`.form_script_choices`), showing per-field
errors, and filling display slots. Replies may arrive in any order: each writes only what no later
edit or later reaction has written. Submit waits for the reactions in flight. A submitted reaction
that returns errors (or fails) keeps the form open, on the first refused field's page; a clean one
sends the answer only when the form it leaves still passes every page's check, else the first
failing page is shown with its field's sentence. A reaction error surfaces loudly, never a
stale/silent value. A static form carries no ``data-reactions`` and every reaction path is dormant.
The script body is a constant — only the field markup the page draws before it is schema-derived
(and escaped).
"""

from __future__ import annotations

import json

from .form_script_choices import CHOICE_LISTS
from .form_script_shapes import SHAPE_CHECKS
from .pages import ALREADY_ANSWERED_TEXT

FORM_SUBMIT_SCRIPT = "".join(
    (
        """<script>
(function () {
  // A form answers for each of its controls by name ahead of its own members, so the radios are
  // grouped under names that are none of them, before the first member is read.
  document.querySelectorAll('input[type="radio"]').forEach(function (radio) { radio.name = 'field-' + radio.name; });
  var form = document.getElementById('askform');
  var err = document.getElementById('err');
  var steps = form.querySelectorAll('.step');
  var rows = form.querySelectorAll('[data-visible-when]');
  var rules = Array.from(rows, function (row) { return JSON.parse(row.getAttribute('data-visible-when')); });
  var back = form.querySelector('[data-nav="back"]');
  var next = form.querySelector('[data-nav="next"]');
  var submit = form.querySelector('[data-nav="submit"]');
  var backLabel = back.textContent;
  var labels = {};
  try { labels = JSON.parse(form.getAttribute('data-labels') || '{}'); } catch (e) { labels = {}; }
  // A reacting form declares its triggers in data-reactions; a static form carries none
  // (null) and every reaction path below is dormant. The reaction round-trip posts to the
  // ticket react door — this page's own callback URL plus its /react sibling — keeping the
  // ticket in the address, exactly the capability that answers the form.
  var reactions = null;
  try { reactions = JSON.parse(form.getAttribute('data-reactions') || 'null'); } catch (e) { reactions = null; }
  var reactUrl = window.location.pathname + '/react';
  var WEEKDAYS = ['sunday','monday','tuesday','wednesday','thursday','friday','saturday'];
  var current = 0;
  // The Next or Submit press being carried out, else null. Presses made meanwhile do nothing; Back
  // withdraws it unless its answer has already left the page.
  var press = null;
  // What keeps late reaction replies in order. Every edit and every reaction sent takes the next
  // number of one clock, and `newest` holds, per thing a reaction may write, the number of the last
  // edit or reaction that wrote it: a reply writes only what nothing newer has written.
  var clock = 0;
  var newest = Object.create(null);
  // The reactions sent and not answered yet, the update of the newest one answered (null when it
  // failed), what waits for them all, and the could-not-update line while it stands.
  var inFlight = 0;
  var lastUpdate = null;
  var waiting = null;
  var updateLine = null;
  // The page's own sentences: the caller's words ride escaped data-* attributes the renderer
  // writes only when set; absent, each reads the platform's own default below. The script stays a
  // byte constant — it reads attributes and writes textContent, never interpolating a caller string
  // into markup, never innerHTML from a caller string, never String.replace (split/join fills the
  // {reason} token so a $-sequence in a reason is never interpreted).
  var DEFAULT_TEXT = {
    rejected: 'Invalid submission, please check your answers.',
    closed: 'This question is closed and takes no more answers.',
    failed: 'Submission failed, please try again.',
    network_error: 'Network error, please try again.',
    update_failed: 'The form could not update, please try again.',
    choose_one: 'Please choose at least one option.',
    date_unavailable: 'That date is unavailable, please choose another.'
  };
  function text(name) {
    var v = form.getAttribute('data-text-' + name);
    return v === null ? DEFAULT_TEXT[name] : v;
  }
  function reasonText(name, reason) {
    var tmpl = form.getAttribute('data-text-' + name);
    if (tmpl !== null) { return tmpl.split('{reason}').join(reason || ''); }
    return reason || DEFAULT_TEXT[name];
  }
  // The page's end state, in the caller's words for it (data-<end>-heading / data-<end>-text).
  function showEnd(end, defaultText) {
    var h = document.createElement('h1');
    h.dir = 'auto';
    var hv = form.getAttribute('data-' + end + '-heading');
    h.textContent = (hv === null) ? 'Done' : hv;
    var p = document.createElement('p');
    p.dir = 'auto';
    var pv = form.getAttribute('data-' + end + '-text');
    p.textContent = (pv === null) ? defaultText : pv;
    document.body.innerHTML = '';
    document.body.appendChild(h);
    document.body.appendChild(p);
  }
  function isEmpty(v) {
    return v === undefined || v === null || v === '' || (Array.isArray(v) && v.length === 0);
  }
  function typedLines(area) {
    return area.value.split(/\\r?\\n/).map(function (s) { return s.trim(); }).filter(Boolean);
  }
  // A number control's value. A whole number past the browser's number type stays the digits typed.
  function numberOf(typed) {
    var n = Number(typed);
    return /^-?[0-9]+$/.test(typed) && !Number.isSafeInteger(n) ? BigInt(typed) : n;
  }
  // JSON text of collected values: a BigInt, which JSON.stringify refuses, is written as its digits.
  function toJson(value) {
    if (typeof value === 'bigint') { return String(value); }
    if (Array.isArray(value)) { return '[' + value.map(toJson).join(',') + ']'; }
    if (value === null || typeof value !== 'object') { return JSON.stringify(value); }
    return '{' + Object.keys(value).map(function (k) {
      return JSON.stringify(k) + ':' + toJson(value[k]);
    }).join(',') + '}';
  }
  function two(n) { return String(n).padStart(2, '0'); }
  // An instant's date and clock time in the browser's zone, as a date-and-time control holds it.
  function clockOf(d) {
    var seconds = d.getSeconds() ? ':' + two(d.getSeconds()) : '';
    return String(d.getFullYear()).padStart(4, '0') + '-' + two(d.getMonth() + 1) + '-' + two(d.getDate()) +
      'T' + two(d.getHours()) + ':' + two(d.getMinutes()) + seconds;
  }
  // A control's value as the answer carries it: a date and time with the browser's offset on that day.
  function valueOf(el) {
    if (el.getAttribute('data-kind') !== 'datetime' || el.value === '') { return el.value; }
    var d = new Date(el.value);
    var clock = clockOf(d);
    var offset = -d.getTimezoneOffset();
    var ahead = Math.abs(offset);
    return clock + (clock.length === 16 ? ':00' : '') + (offset < 0 ? '-' : '+') +
      two(Math.floor(ahead / 60)) + ':' + two(ahead % 60);
  }
  // The shown fields' values by field name. The map has no prototype: a field may be named as one
  // of Object's own members.
  function collect() {
    var values = Object.create(null);
    var controls = form.querySelectorAll('[data-field]');
    for (var i = 0; i < controls.length; i++) {
      var el = controls[i];
      var row = el.closest('[data-field-row]');
      if (row && row.hidden) { continue; }
      var name = el.getAttribute('data-field');
      var kind = el.getAttribute('data-kind');
      if (kind === 'boolean' && el.type === 'radio') {
        if (el.checked) { values[name] = el.value === 'true'; }
      } else if (kind === 'boolean') {
        values[name] = el.checked;
      } else if (kind === 'array') {
        if (!(name in values)) { values[name] = []; }
        if (el.checked) { values[name].push(el.value); }
      } else if (kind === 'arraytext') {
        var lines = typedLines(el);
        if (lines.length) { values[name] = lines; }
      } else if (el.type === 'radio') {
        if (el.checked) { values[name] = el.value; }
      } else if (kind === 'number') {
        if (el.value !== '') { values[name] = numberOf(el.value); }
      } else {
        if (el.value !== '') { values[name] = valueOf(el); }
      }
    }
    Object.keys(values).forEach(function (k) {
      if (Array.isArray(values[k]) && values[k].length === 0) { delete values[k]; }
    });
    return values;
  }
  // Whether two JSON values are equal by value, lists and objects included.
  function sameValue(a, b) {
    if (typeof a === 'bigint') { a = Number(a); }
    if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') { return a === b; }
    var keys = Object.keys(a);
    return Array.isArray(a) === Array.isArray(b) && keys.length === Object.keys(b).length &&
      keys.every(function (k) { return Object.prototype.hasOwnProperty.call(b, k) && sameValue(a[k], b[k]); });
  }
  function evalVisible(vw, values) {
    var v = vw.field in values ? values[vw.field] : null;
    if ('equals' in vw) { return sameValue(v, vw.equals); }
    if ('in' in vw) { return vw['in'].some(function (one) { return sameValue(v, one); }); }
    return !isEmpty(v);
  }
  // Each conditional row shown or hidden by its rule. A rule reads only the shown fields' values,
  // which is what the answer door is sent, so a row that hides may hide the rows that follow it:
  // the rules are judged again until no row changes, at most once per conditional row.
  function applyConditional() {
    var i;
    for (i = 0; i < rows.length; i++) { rows[i].hidden = false; }
    for (var pass = 0, changed = true; changed && pass < rows.length; pass++) {
      var values = collect();
      changed = false;
      for (i = 0; i < rows.length; i++) {
        var hide = !evalVisible(rules[i], values);
        if (rows[i].hidden !== hide) { rows[i].hidden = hide; changed = true; }
      }
    }
  }
  // A range END's START control while its row is shown, else null: a hidden START is no pair.
  function shownStart(el) {
    var name = el.getAttribute('data-range-start');
    var control = name !== null ? controlsFor(name)[0] : null;
    if (!control) { return null; }
    var row = control.closest('[data-field-row]');
    return row && row.hidden ? null : control;
  }
  // Each range END date control and its own declared lower bound (null when none), read once.
  var rangeEndMins = new Map();
  form.querySelectorAll('input[data-range-start]').forEach(function (el) {
    if (el.type === 'date') { rangeEndMins.set(el, el.getAttribute('min')); }
  });
  // A range END date control's value below its own declared lower bound (any other control's
  // underflow is its own bound's).
  function underOwnMin(el) {
    if (!rangeEndMins.has(el)) { return true; }
    var own = rangeEndMins.get(el);
    return own !== null && el.value < own;
  }
  // Each range END date control is bounded by the later of its own min and its shown date
  // START's date, so its picker offers no day before the START.
  function boundRangeEnds() {
    rangeEndMins.forEach(function (own, el) {
      var start = shownStart(el);
      var day = start && start.type === 'date' ? start.value : '';
      var low = day !== '' && (own === null || day > own) ? day : own;
      if (low === null) { el.removeAttribute('min'); } else { el.setAttribute('min', low); }
    });
  }
  // What follows the entered values: each conditional row shown or hidden, then each range END's
  // bound from its START as now shown.
  function refreshFromValues() {
    applyConditional();
    boundRangeEnds();
  }
  // A value as the review readback draws it: a choice by its label, a list joined, a boolean in its
  // two words (data-true-label / data-false-label on its control), a date and time as its control
  // holds it, else the value as text.
  function readbackText(name, value) {
    if (Array.isArray(value)) { return value.map(function (v) { return choiceText(name, v); }).join(', '); }
    if (typeof value === 'boolean') {
      return controlsFor(name)[0].getAttribute(value ? 'data-true-label' : 'data-false-label');
    }
    var control = controlsFor(name)[0];
    if (control.getAttribute('data-kind') === 'datetime') { return control.value.replace('T', ' '); }
    return choiceText(name, value);
  }
  function fillReadback(step) {
    var dl = step.querySelector('[data-readback]');
    if (!dl) { return; }
    var values = collect();
    dl.innerHTML = '';
    var emptyLine = step.querySelector('[data-review-empty]');
    if (emptyLine) { emptyLine.parentNode.removeChild(emptyLine); }
    Object.keys(labels).forEach(function (name) {
      if (!(name in values)) { return; }
      var dt = document.createElement('dt'); dt.textContent = labels[name];
      var dd = document.createElement('dd');
      dd.textContent = readbackText(name, values[name]);
      dl.appendChild(dt); dl.appendChild(dd);
    });
    var emptyText = form.getAttribute('data-text-review_empty');
    if (emptyText !== null && !dl.children.length) {
      emptyLine = document.createElement('p');
      emptyLine.setAttribute('data-review-empty', '');
      emptyLine.textContent = emptyText;
      dl.parentNode.insertBefore(emptyLine, dl.nextSibling);
    }
  }
  // The caller's progress line stands above the shown step of a form of several steps.
  var progressText = form.getAttribute('data-text-step_progress');
  var progress = null;
  if (progressText !== null && steps.length > 1) {
    progress = document.createElement('p');
    progress.dir = 'auto';
    progress.setAttribute('data-step-progress', '');
    form.insertBefore(progress, steps[0]);
  }
  function controlsFor(name) {
    var all = form.querySelectorAll('[data-field]');
    var out = [];
    for (var i = 0; i < all.length; i++) {
      if (all[i].getAttribute('data-field') === name) { out.push(all[i]); }
    }
    return out;
  }
  function rowFor(name) {
    var allRows = form.querySelectorAll('[data-field-row]');
    for (var i = 0; i < allRows.length; i++) {
      if (allRows[i].getAttribute('data-field-row') === name) { return allRows[i]; }
    }
    return null;
  }
  function setFieldValue(name, value) {
    var cs = controlsFor(name);
    for (var i = 0; i < cs.length; i++) {
      var el = cs[i];
      var kind = el.getAttribute('data-kind');
      if (kind === 'boolean' && el.type !== 'radio') {
        el.checked = (value === true);
      } else if (kind === 'array') {
        el.checked = Array.isArray(value) && value.indexOf(el.value) !== -1;
      } else if (kind === 'arraytext') {
        el.value = Array.isArray(value) ? value.join('\\n') : '';
      } else if (el.type === 'radio') {
        el.checked = value !== null && value !== undefined && String(el.value) === String(value);
      } else {
        var held = (value === undefined || value === null) ? '' : value;
        if (kind === 'datetime' && held !== '') { held = clockOf(new Date(String(held).toUpperCase())); }
        el.value = held;
        // A control of times judges its value by the minute unless its step says the second.
        if (el.type === 'time' || kind === 'datetime') { el.step = el.value.split(':').length > 2 ? '1' : '60'; }
      }
    }
  }
""",
        CHOICE_LISTS,
        SHAPE_CHECKS,
        """  function clearFieldErrors() {
    var prev = form.querySelectorAll('.field-error');
    for (var i = 0; i < prev.length; i++) { prev[i].parentNode.removeChild(prev[i]); }
  }
  // A field's row, or (for an END drawn inside a grouped date range) the row its control sits in.
  function rowOfField(name) {
    var row = rowFor(name);
    if (row) { return row; }
    var cs = controlsFor(name);
    return cs.length ? cs[0].closest('[data-field-row]') : null;
  }
  function pinFieldError(name, message) {
    var row = rowOfField(name);
    if (!row) { return null; }
    var box = document.createElement('div');
    box.className = 'field-error';
    box.dir = 'auto';
    box.setAttribute('role', 'alert');
    box.textContent = message;
    row.appendChild(box);
    return row;
  }
  function applyErrors(errors) {
    clearFieldErrors();
    Object.keys(errors).forEach(function (name) { pinFieldError(name, errors[name]); });
  }
  // Show the first step that holds one of the named fields (showing a step keeps every pinned box).
  function turnToFirst(names) {
    for (var s = 0; s < steps.length; s++) {
      for (var n = 0; n < names.length; n++) {
        var row = rowOfField(names[n]);
        if (row === null || !steps[s].contains(row)) { continue; }
        if (s !== current) { current = s; show(s); }
        return;
      }
    }
  }
  // The caller's sentence of a field (its data-required / data-invalid), on its control or on the
  // group its choices sit in; null when unset.
  function fieldWords(name, attribute) {
    var control = controlsFor(name)[0];
    var holder = control && (control.hasAttribute(attribute) ? control : control.closest('fieldset'));
    return holder ? holder.getAttribute(attribute) : null;
  }
  // An image slot's value is its picture's source: a value draws an <img>, null or '' the
  // alt-text paragraph; the element is swapped when the other one is needed.
  function drawImageSlot(el, value) {
    var empty = value === null || value === '';
    var isImg = el.tagName === 'IMG';
    if (empty && !isImg) { return; }
    if (!empty && isImg) { el.setAttribute('src', String(value)); return; }
    var next = document.createElement(empty ? 'p' : 'img');
    next.setAttribute('data-slot', el.getAttribute('data-slot'));
    next.setAttribute('data-slot-kind', 'image');
    if (empty) { next.className = 'display-alt'; next.textContent = el.getAttribute('alt') || ''; }
    else { next.setAttribute('alt', el.textContent || ''); next.setAttribute('src', String(value)); }
    el.parentNode.replaceChild(next, el);
  }
  // Take the right to write `target` for the edit or reaction numbered `at`, unless a newer one wrote it.
  function claim(target, at) {
    if (newest[target] > at) { return false; }
    newest[target] = at;
    return true;
  }
  function applyDisplay(display, at) {
    var slots = form.querySelectorAll('[data-slot]');
    Object.keys(display).forEach(function (slot) {
      if (!claim('display ' + slot, at)) { return; }
      var v = display[slot];
      for (var i = 0; i < slots.length; i++) {
        if (slots[i].getAttribute('data-slot') !== slot) { continue; }
        if (slots[i].getAttribute('data-slot-kind') === 'image') { drawImageSlot(slots[i], v); }
        else { slots[i].textContent = v === null ? (slots[i].getAttribute('data-slot-text') || '') : String(v); }
      }
    });
  }
  function applyUpdate(update, at) {
    // The new lists are drawn first (a pick they no longer offer is dropped), then the update's
    // values are laid on the drawn controls.
    var options = update.options || {};
    var values = update.values || {};
    Object.keys(options).forEach(function (n) { if (claim('options ' + n, at)) { rebuildChoices(n, options[n]); } });
    Object.keys(values).forEach(function (n) { if (claim('value ' + n, at)) { setFieldValue(n, values[n]); } });
    if (update.display) { applyDisplay(update.display, at); }
    refreshFromValues();
    fillReadback(steps[current]);
  }
  // Whether a reaction neither failed (null) nor refused a field.
  function isClean(update) {
    return update !== null && !Object.keys(update.errors || {}).length;
  }
  // What a reaction says beside its update: its field errors, or the line of one that failed. The
  // could-not-update line leaves with the next reaction that works.
  function showOutcome(update, failure) {
    if (update === null) { err.textContent = updateLine = failure; return; }
    applyErrors(update.errors || {});
    if (updateLine !== null && err.textContent === updateLine) { err.textContent = ''; }
    updateLine = null;
  }
  // Send one reaction. `cb`, when given, is the press that holds for it: it is told the update (null
  // when the reaction failed) and the door's status.
  function postReaction(event, cb) {
    var at = ++clock;
    inFlight++;
    fetch(reactUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: toJson({ event: event, values: collect() })
    }).then(function (resp) {
      if (resp.status === 200) {
        return resp.json().then(function (data) { return { update: data.data.update, status: 200 }; });
      }
      return resp.json().then(function (data) { return data && data.error; }, function () { return ''; })
        .then(function (reason) {
          return { update: null, failure: reasonText('update_failed', reason), status: resp.status };
        });
    }).catch(function () {
      return { update: null, failure: text('network_error') };
    }).then(function (reply) {
      inFlight--;
      if (reply.update !== null) { applyUpdate(reply.update, at); }
      var latest = claim('outcome', at);
      if (latest) { lastUpdate = reply.update; }
      // An older reaction's outcome is shown only where it is what holds a press.
      if (latest || (cb && !isClean(reply.update))) { showOutcome(reply.update, reply.failure); }
      if (cb) { cb(reply.update, reply.status); }
      if (!inFlight && waiting) {
        var go = waiting;
        waiting = null;
        go();
      }
    });
  }
  function maybeReactField(target) {
    var name = target.getAttribute('data-field');
    if (name && reactions && reactions.field_changed.indexOf(name) !== -1) {
      postReaction({ kind: 'field_changed', field: name });
    }
  }
  // The line of a refused answer: the caller's sentence with its {reason} filled when set, else the
  // page's own line beside a pinned sentence, else the door's sentence itself.
  function refusalLine(pinned, reason) {
    var own = form.getAttribute('data-text-rejected') !== null;
    return pinned && !own ? text('rejected') : reasonText('rejected', reason);
  }
  // A refusal the person can answer again: each refused field's sentence is pinned once under it and
  // the first one's step shown. The door names one field with its own sentence, which gives way to
  // the caller's for that field, or the fields its submit check refused, each with the check's.
  function showRefusal(data, answer) {
    if (data.errors) {
      applyErrors(data.errors);
      turnToFirst(Object.keys(data.errors));
      err.textContent = refusalLine(true);
      return;
    }
    var row = null;
    if (typeof data.field === 'string') {
      var words = fieldWords(data.field, data.field in answer ? 'data-invalid' : 'data-required');
      clearFieldErrors();
      row = pinFieldError(data.field, words === null ? data.error : words);
      turnToFirst([data.field]);
    }
    err.textContent = refusalLine(row !== null, data.error);
  }
  // A refusal no other answer changes: the question was withdrawn (the door's reason) or is gone.
  function showClosed(reason) {
    err.textContent = form.getAttribute('data-text-closed') === null && reason
      ? text('closed') + ' ' + reason : reasonText('closed', reason);
  }
  function sendAnswer() {
    var answer = collect();
    press.sent = true;
    fetch(window.location.href, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: toJson({ answer: answer })
    }).then(function (resp) {
      if (resp.status === 200) {
        return resp.json().then(function (data) {
          if (data.data.status === 'already_answered') {
            showEnd('done', """,
        json.dumps(ALREADY_ANSWERED_TEXT),
        """);
          } else {
            showEnd('submitted', 'Your response has been submitted.');
          }
        });
      }
      press = null;
      if (resp.status === 400) {
        return resp.json().then(function (data) { showRefusal(data, answer); }, function () {
          err.textContent = reasonText('rejected');
        });
      }
      if (resp.status === 404) { showClosed(''); return; }
      if (resp.status === 409) {
        return resp.json().then(function (data) { showClosed(data.error); }, function () { showClosed(''); });
      }
      err.textContent = text('failed');
    }).catch(function () {
      press = null;
      err.textContent = text('network_error');
    });
  }
  function show(i) {
    for (var s = 0; s < steps.length; s++) { steps[s].hidden = (s !== i); }
    back.hidden = (i === 0);
    var last = (i === steps.length - 1);
    next.hidden = last;
    submit.hidden = !last;
    // The shown step's primary button reads its own data-button-label (the caller's word for
    // this page's Next/Submit), else the surface's generic word. A hidden button has no text:
    // the row's direction is taken from its first text, a hidden one's too.
    var bl = steps[i].getAttribute('data-button-label');
    back.textContent = back.hidden ? '' : backLabel;
    next.textContent = last ? '' : bl || 'Next';
    submit.textContent = last ? bl || 'Submit' : '';
    err.textContent = '';
    if (progress) {
      progress.textContent = progressText.split('{step}').join(i + 1).split('{steps}').join(steps.length);
    }
    refreshFromValues();
    fillReadback(steps[i]);
    var focusTarget = steps[i].querySelector('[data-field]')
      || steps[i].querySelector('input, select, textarea')
      || steps[i].querySelector('h2');
    if (focusTarget) {
      // WebKit types nothing into a date focused before its first layout; reading a size lays it out.
      void focusTarget.offsetWidth;
      focusTarget.focus();
    }
  }
  function stepValid(i) {
    clearFieldErrors();
    var controls = steps[i].querySelectorAll('[data-field]');
    for (var c = 0; c < controls.length; c++) {
      var el = controls[c];
      var crow = el.closest('[data-field-row]');
      if (crow && crow.hidden) { continue; }
      if (el.validity && el.validity.valueMissing) {
        // The caller's required sentence when set, pinned like a broken shape; else the
        // browser's own prompt.
        var own = el.getAttribute('data-required');
        if (own === null) { el.reportValidity(); return false; }
        pinFieldError(el.getAttribute('data-field'), own);
        el.focus();
        return false;
      }
      var problem = shapeError(el);
      if (problem !== null) {
        pinFieldError(el.getAttribute('data-field'), problem);
        el.focus();
        return false;
      }
      if (browserJudges(el) && el.checkValidity && !el.checkValidity()) { el.reportValidity(); return false; }
    }
    var groups = steps[i].querySelectorAll('[data-array-required="1"]');
    for (var g = 0; g < groups.length; g++) {
      if (groups[g].closest('[data-field-row]').hidden) { continue; }
      if (!groups[g].querySelector('input[type="checkbox"]:checked')) {
        var groupWords = groups[g].getAttribute('data-required');
        err.textContent = groupWords === null ? text('choose_one') : groupWords;
        return false;
      }
    }
    var dates = steps[i].querySelectorAll('input[data-unavailable]');
    for (var d = 0; d < dates.length; d++) {
      var drow = dates[d].closest('[data-field-row]');
      if (drow && drow.hidden) { continue; }
      if (dateUnavailable(dates[d])) {
        err.textContent = text('date_unavailable');
        dates[d].focus();
        return false;
      }
    }
    return true;
  }
  // The shown step's Next, by its button or by Enter in one of its fields.
  function goNext() {
    if (press || !stepValid(current)) { return; }
    var title = steps[current].getAttribute('data-page-title');
    if (!reactions || !title || reactions.page_advanced.indexOf(title) === -1) { current++; show(current); return; }
    var mine = press = {};
    postReaction({ kind: 'page_advanced', page: title }, function (update) {
      if (press === mine) { advanceAfterReaction(update); }
    });
  }
  // A failed reaction or one returning per-field errors holds the page; otherwise the page the
  // folded update leaves is checked again before the next one is shown.
  function advanceAfterReaction(update) {
    press = null;
    if (!isClean(update)) { return; }
    if (!stepValid(current)) { return; }
    current++; show(current);
  }
  // Every page checked in order; the first that fails becomes the shown page and is checked
  // again there, so its sentence shows on screen.
  function formValid() {
    for (var i = 0; i < steps.length; i++) {
      if (stepValid(i)) { continue; }
      current = i; show(i); stepValid(i);
      return false;
    }
    return true;
  }
  // Submit held by a reaction: the press ends, and the first field it refused is brought to view.
  function holdSubmit(update) {
    press = null;
    if (update !== null) { turnToFirst(Object.keys(update.errors || {})); }
  }
  // Carry the Submit press on once every reaction in flight has been answered, so the answer holds
  // their results. A form they left failed, refused or no longer valid is held.
  function afterReactions(go) {
    if (!inFlight) { go(); return; }
    var mine = press;
    waiting = function () {
      if (press !== mine) { return; }
      if (!isClean(lastUpdate)) { holdSubmit(lastUpdate); return; }
      if (!formValid()) { press = null; return; }
      go();
    };
  }
  // A failed submitted reaction or one returning per-field errors holds the form; otherwise the
  // form the folded update leaves is checked again, every page, before the answer is sent. A door
  // that takes no more reactions (404, 409) leaves it to the answer door to say how the question ended.
  function sendAfterReaction(update, status) {
    if (status === 404 || status === 409) { sendAnswer(); return; }
    if (!isClean(update)) { holdSubmit(update); return; }
    if (!formValid()) { press = null; return; }
    afterReactions(sendAnswer);
  }
  back.addEventListener('click', function () {
    if (press && !press.sent) { press = null; }
    if (current > 0) { current--; show(current); }
  });
  next.addEventListener('click', goNext);
  form.addEventListener('input', function (ev) {
    var name = ev.target.getAttribute('data-field');
    if (name) { claim('value ' + name, ++clock); }
    refreshFromValues();
  });
  form.addEventListener('change', function (ev) { refreshFromValues(); maybeReactField(ev.target); });
  form.querySelectorAll('[data-instant]').forEach(function (el) {
    setFieldValue(el.getAttribute('data-field'), el.getAttribute('data-instant'));
  });
  show(0);
  // Enter in a field submits the form from any step; only the last step sends it.
  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (current < steps.length - 1) { goNext(); return; }
    if (press) { return; }
    err.textContent = '';
    if (!stepValid(current)) { return; }
    press = {};
    afterReactions(function () {
      if (!reactions || !reactions.submitted) { sendAnswer(); return; }
      // The consumer checks the whole form before acceptance; the answer is sent once its
      // reaction answers clean and the form it leaves still passes.
      var mine = press;
      postReaction({ kind: 'submitted' }, function (update, status) {
        if (press === mine) { sendAfterReaction(update, status); }
      });
    });
  });
})();
</script>
""",
    )
)
