"""The form page script's shape checks: whether one control's value has its declared shape, and its sentence.

Function declarations of the page script's one closure (:mod:`.form_script`), over the attributes a
control carries: the browser's own constraint states (an email control's aside), the schema
``pattern`` and the platform's format regex, a range END's order and span against a shown START, and
a date's unavailable days. A value whose schema ``pattern`` the browser cannot test as the answer
door does is left to the door.
"""

SHAPE_CHECKS = """  function dateUnavailable(el) {
    var raw = el.getAttribute('data-unavailable');
    if (!raw || !el.value) { return false; }
    var list; try { list = JSON.parse(raw); } catch (e) { return false; }
    var day = el.value.slice(0, 10);
    var p = day.split('-');
    var d = new Date(Date.UTC(Number(p[0]), Number(p[1]) - 1, Number(p[2])));
    var weekday = WEEKDAYS[d.getUTCDay()];
    for (var i = 0; i < list.length; i++) {
      var entry = String(list[i]).toLowerCase();
      if (entry === day || entry === weekday) { return true; }
    }
    return false;
  }
  // The sentence for a control's broken shape: the caller's own (data-invalid), else the
  // platform's sentence for that kind (data-msg-<kind>), else the page's refusal line, which has no
  // reason to fill.
  function shapeSentence(el, kind) {
    var own = el.getAttribute('data-invalid');
    if (own !== null) { return own; }
    var platform = el.getAttribute('data-msg-' + kind);
    return platform !== null ? platform : reasonText('rejected');
  }
  // A regex the browser cannot compile (another dialect's syntax) is left to the answer door,
  // which checks every shape again and refuses with the field named. The unicode flag is what makes
  // the browser refuse an escape it does not know (\\A, \\Z) instead of reading a plain letter.
  function regexFails(source, value) {
    var re;
    try { re = new RegExp(source, 'u'); } catch (e) { return false; }
    return !re.test(value);
  }
  // The answer door reads a schema pattern in its own dialect, whose class escapes (\\w, \\d, \\s,
  // \\b) take letters and digits of every script and whose $ also stands before a closing line
  // break: a value either of them turns on is the door's to judge.
  function doorReadsOtherwise(source, value) {
    return (/[^\\x00-\\x7f]/.test(value) && /\\\\[wdsb]/i.test(source)) || value.slice(-1) === '\\n';
  }
  // The day number of a value's written date: its leading YYYY-MM-DD (a date-time value's date part).
  function dayNumber(iso) {
    var p = iso.slice(0, 10).split('-');
    return Date.UTC(Number(p[0]), Number(p[1]) - 1, Number(p[2])) / 86400000;
  }
  // The seconds since midnight an HH:MM[:SS] value names.
  function secondsOf(time) {
    var p = time.split(':');
    return Number(p[0]) * 3600 + Number(p[1]) * 60 + (p.length > 2 ? Number(p[2]) : 0);
  }
  // A range END's time before its shown START's time on the same date (dates and times given).
  function timeBeforeStart(el, value) {
    var startTimeName = el.getAttribute('data-range-start-time');
    if (startTimeName === null) { return false; }
    var endDate = controlsFor(el.getAttribute('data-time-of'))[0];
    var startDate = endDate ? shownStart(endDate) : null;
    var startTime = controlsFor(startTimeName)[0];
    if (!endDate || !startDate || !startTime) { return false; }
    if (!endDate.value || !startDate.value || !startTime.value) { return false; }
    return dayNumber(endDate.value) === dayNumber(startDate.value) && secondsOf(value) < secondsOf(startTime.value);
  }
  // Whether a control's bounds are days: a date's, or a date and time's.
  function boundByDay(el) { return el.type === 'date' || el.type === 'datetime-local'; }
  // Whether the browser's own verdict on a control's value counts. An email control's does not: it
  // refuses addresses the platform's format regex takes.
  function browserJudges(el) { return el.type !== 'email'; }
  // The control's first broken shape as its sentence, or null. Native constraint states map to
  // their kind; the schema pattern and the platform's format regex are tested with an unanchored
  // RegExp search (JSON Schema's semantics); a range END checks its order and inclusive span
  // against its shown START by written date (a pair of two date-time ends, marked
  // data-range-instant, is ordered by the answer door), and a range END's time its order against
  // the START's time on the same date. A range END date below a START-drawn min but not below its
  // own is an order error, not a bound one. An empty value is unfilled — a required one shows the
  // caller's required sentence when set, else the browser's own prompt.
  function shapeError(el) {
    var v = browserJudges(el) ? el.validity : null;
    if (v && v.badInput && (el.type === 'time' || el.type === 'datetime-local')) { return shapeSentence(el, 'format'); }
    if (v && (v.badInput || v.stepMismatch)) { return shapeSentence(el, 'type'); }
    if (v && v.rangeUnderflow && underOwnMin(el)) {
      return shapeSentence(el, boundByDay(el) ? 'min_date' : 'minimum');
    }
    if (v && v.rangeOverflow) { return shapeSentence(el, boundByDay(el) ? 'max_date' : 'maximum'); }
    var value = (typeof el.value === 'string') ? valueOf(el) : '';
    if (value === '' || el.type === 'checkbox' || el.type === 'radio' || el.tagName === 'SELECT') { return null; }
    var length = Array.from(value).length;
    if (el.minLength > 0 && length < el.minLength) { return shapeSentence(el, 'min_length'); }
    if (el.maxLength >= 0 && length > el.maxLength) { return shapeSentence(el, 'max_length'); }
    var formatPattern = el.getAttribute('data-format-pattern');
    if (formatPattern !== null && regexFails(formatPattern, value)) { return shapeSentence(el, 'format'); }
    var pattern = el.getAttribute('data-pattern');
    if (pattern !== null && !doorReadsOtherwise(pattern, value) && regexFails(pattern, value)) {
      return shapeSentence(el, 'pattern');
    }
    if (el.hasAttribute('data-range-start') && !el.hasAttribute('data-range-instant')) {
      var startControl = shownStart(el);
      if (startControl && startControl.value) {
        var days = dayNumber(value) - dayNumber(startControl.value) + 1;
        if (days < 1) { return shapeSentence(el, 'range_order'); }
        var low = el.getAttribute('data-min-days');
        var high = el.getAttribute('data-max-days');
        if ((low !== null && days < Number(low)) || (high !== null && days > Number(high))) {
          return shapeSentence(el, 'range_span');
        }
      }
    }
    if (timeBeforeStart(el, value)) { return shapeSentence(el, 'range_order'); }
    return null;
  }
"""
