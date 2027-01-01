"""The form page script's choice lists: drawing the one a reaction returns, and reading a choice's label.

Function declarations of the page script's one closure (:mod:`.form_script`). A list is drawn as the
server draws it: each option's second line as a ``choice-desc`` line under a radio/checkbox/chip
label or folded onto a ``<select>`` row, a select's empty-state prompt kept, and a list field that
had no choices (a text area) as a checkbox group in its place.
"""

CHOICE_LISTS = """  function optionLabel(o) {
    return (o.label !== undefined && o.label !== null && o.label !== '') ? String(o.label) : String(o.value);
  }
  function optionSecondLine(o) {
    return (typeof o.description === 'string' && o.description.trim() !== '') ? o.description : null;
  }
  // The label of the option of `name` whose value is `value`, as the person chose it; a value that
  // is no drawn option reads as itself. A select's option whose second line is folded onto its text
  // carries its label alone as data-label.
  function choiceText(name, value) {
    var cs = controlsFor(name);
    for (var i = 0; i < cs.length; i++) {
      if (cs[i].tagName === 'SELECT') {
        for (var j = 0; j < cs[i].options.length; j++) {
          var opt = cs[i].options[j];
          if (opt.value !== value) { continue; }
          return opt.hasAttribute('data-label') ? opt.getAttribute('data-label') : opt.textContent;
        }
      } else if ((cs[i].type === 'radio' || cs[i].type === 'checkbox') && cs[i].value === value) {
        return cs[i].nextSibling.textContent.trim();
      }
    }
    return String(value);
  }
  // A list field drawn as a text area (no choices when the form was sent) redrawn as the empty
  // group its choices go into, with the field's label, second line and words.
  function groupInPlaceOf(area) {
    var label = area.closest('label');
    var fieldset = document.createElement('fieldset');
    var legend = document.createElement('legend');
    legend.textContent = label.firstChild.textContent;
    fieldset.appendChild(legend);
    var hint = label.querySelector('small.hint');
    if (hint) { fieldset.appendChild(hint); }
    if (area.required) { fieldset.setAttribute('data-array-required', '1'); }
    ['data-required', 'data-msg-min_items', 'data-invalid'].forEach(function (words) {
      if (area.hasAttribute(words)) { fieldset.setAttribute(words, area.getAttribute(words)); }
    });
    label.parentNode.replaceChild(fieldset, label);
    return fieldset;
  }
  function rebuildChoices(name, options) {
    if (!Array.isArray(options)) { return; }
    var cs = controlsFor(name);
    if (!cs.length) { return; }
    var first = cs[0];
    if (first.tagName === 'SELECT') {
      var prev = first.value;
      var blankText = (first.options.length && first.options[0].value === '')
        ? first.options[0].textContent : '\\u2014';
      first.innerHTML = '';
      var blank = document.createElement('option');
      blank.value = ''; blank.textContent = blankText;
      first.appendChild(blank);
      options.forEach(function (o) {
        var opt = document.createElement('option');
        var second = optionSecondLine(o);
        opt.value = o.value;
        opt.textContent = second === null ? optionLabel(o) : optionLabel(o) + ' \\u2014 ' + second;
        if (second !== null) { opt.setAttribute('data-label', optionLabel(o)); }
        first.appendChild(opt);
      });
      var offered = options.some(function (o) { return String(o.value) === prev; });
      first.value = offered ? prev : '';
      return;
    }
    var typed = first.getAttribute('data-kind') === 'arraytext' ? typedLines(first) : [];
    var fieldset = first.closest('fieldset') || groupInPlaceOf(first);
    var isArray = first.type !== 'radio';
    var isChip = fieldset.classList.contains('chips');
    var wasRequired = first.hasAttribute('required');
    var requiredWords = first.getAttribute('data-required');
    var selected = Object.create(null);
    typed.forEach(function (line) { selected[line] = true; });
    for (var i = 0; i < cs.length; i++) { if (cs[i].checked) { selected[cs[i].value] = true; } }
    var old = fieldset.querySelectorAll('label.choice');
    for (var j = 0; j < old.length; j++) { old[j].parentNode.removeChild(old[j]); }
    options.forEach(function (o) {
      var label = document.createElement('label');
      label.className = isChip ? 'choice chip' : 'choice';
      var input = document.createElement('input');
      input.setAttribute('type', isArray ? 'checkbox' : 'radio');
      if (!isArray) { input.setAttribute('name', 'field-' + name); }
      input.setAttribute('data-field', name);
      input.setAttribute('data-kind', isArray ? 'array' : 'string');
      input.setAttribute('value', o.value);
      if (!isArray && wasRequired) { input.setAttribute('required', ''); }
      if (!isArray && requiredWords !== null) { input.setAttribute('data-required', requiredWords); }
      if (selected[o.value]) { input.checked = true; }
      label.appendChild(input);
      label.appendChild(document.createTextNode(' ' + optionLabel(o)));
      var second = optionSecondLine(o);
      if (second !== null) {
        var small = document.createElement('small');
        small.className = 'choice-desc';
        small.textContent = second;
        label.appendChild(small);
      }
      fieldset.appendChild(label);
    });
  }
"""
