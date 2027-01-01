import { describe, expect, it } from 'vitest';

import {
  cardOptionsOf,
  clientMessageIdOf,
  facetOf,
  footerOf,
  formPagesOf,
  formPrefillOf,
  formReactionsOf,
  formUpdateOf,
  headerOf,
  isTimestamp,
  locationOf,
  mediaOf,
  messageReactionOf,
  optionsOf,
  parseJson,
  sectionsOf,
} from '@/frame-parse';

const MEDIA_REF = `/api/interactions/media/${'M'.repeat(43)}`;
const NO_IMAGE_SLOTS: ReadonlySet<string> = new Set();

describe('parseJson', () => {
  it('returns null for empty input, invalid JSON, and non-object JSON', () => {
    expect(parseJson('')).toBeNull();
    expect(parseJson('not json')).toBeNull();
    expect(parseJson('[1,2]')).toBeNull();
    expect(parseJson('42')).toBeNull();
  });

  it('returns the parsed object for a JSON object', () => {
    expect(parseJson('{"a":1}')).toEqual({ a: 1 });
  });
});

describe('isTimestamp', () => {
  it('accepts a parseable date string and rejects non-strings and unparseable text', () => {
    expect(isTimestamp('2026-10-05T00:00:00Z')).toBe(true);
    expect(isTimestamp('not a date')).toBe(false);
    expect(isTimestamp(123)).toBe(false);
  });
});

describe('optionsOf', () => {
  it('maps absent to null, a string list to itself, and anything else to undefined', () => {
    expect(optionsOf(null)).toBeNull();
    expect(optionsOf(undefined)).toBeNull();
    expect(optionsOf(['a', 'b'])).toEqual(['a', 'b']);
    expect(optionsOf('a')).toBeUndefined();
    expect(optionsOf([1])).toBeUndefined();
  });
});

describe('messageReactionOf', () => {
  const PUT = { message_id: 'm1', direction: 'in', emoji: '👍', removed: false };

  it('reads the message, the side, the emoji and whether it was taken off', () => {
    expect(messageReactionOf(PUT)).toEqual({
      messageId: 'm1',
      direction: 'in',
      emoji: '👍',
      removed: false,
    });
    expect(messageReactionOf({ ...PUT, direction: 'out', removed: true })).toMatchObject({
      direction: 'out',
      removed: true,
    });
  });

  it.each([
    ['no message id', { message_id: undefined }],
    ['a blank message id', { message_id: ' ' }],
    ['an unknown side', { direction: 'sideways' }],
    ['no emoji', { emoji: null }],
    ['a blank emoji', { emoji: '' }],
    ['a removal that is no boolean', { removed: 'no' }],
  ])('refuses %s', (_label, off) => {
    expect(messageReactionOf({ ...PUT, ...off })).toBeUndefined();
  });
});

describe('cardOptionsOf', () => {
  it('maps absent to null and an empty or non-array list to undefined', () => {
    expect(cardOptionsOf(null)).toBeNull();
    expect(cardOptionsOf([])).toBeUndefined();
    expect(cardOptionsOf('x')).toBeUndefined();
  });

  it('parses a valid reply option, keeping an absent description/id as null', () => {
    expect(cardOptionsOf([{ kind: 'reply', text: 'Yes' }])).toEqual([
      { kind: 'reply', text: 'Yes', description: null, id: null },
    ]);
  });

  it('rejects a reply with a blank text, a non-string description, or a non-string id', () => {
    expect(cardOptionsOf([{ kind: 'reply', text: '  ' }])).toBeUndefined();
    expect(cardOptionsOf([{ kind: 'reply', text: 'Yes', description: 123 }])).toBeUndefined();
    expect(cardOptionsOf([{ kind: 'reply', text: 'Yes', id: 123 }])).toBeUndefined();
  });

  it('parses a link option and rejects a blank label or a non-http(s) url', () => {
    expect(cardOptionsOf([{ kind: 'link', label: 'Site', url: 'https://example.test/x' }])).toEqual(
      [{ kind: 'link', label: 'Site', url: 'https://example.test/x' }],
    );
    expect(
      cardOptionsOf([{ kind: 'link', label: '', url: 'https://example.test/x' }]),
    ).toBeUndefined();
    expect(
      cardOptionsOf([{ kind: 'link', label: 'Site', url: 'ftp://example.test' }]),
    ).toBeUndefined();
    expect(cardOptionsOf([{ kind: 'link', label: 'Site', url: 123 }])).toBeUndefined();
  });

  it('rejects a non-record entry', () => {
    expect(cardOptionsOf([123])).toBeUndefined();
  });
});

describe('sectionsOf', () => {
  it('maps absent to null and an empty or non-record section to undefined', () => {
    expect(sectionsOf(null)).toBeNull();
    expect(sectionsOf([])).toBeUndefined();
    expect(sectionsOf([123])).toBeUndefined();
  });

  it('rejects a section with a blank title or an empty/non-array rows list', () => {
    expect(sectionsOf([{ title: '', rows: [{ kind: 'reply', text: 'a' }] }])).toBeUndefined();
    expect(sectionsOf([{ title: 'T', rows: [] }])).toBeUndefined();
    expect(sectionsOf([{ title: 'T', rows: 'x' }])).toBeUndefined();
  });

  it('rejects a section whose row is an off-shape reply', () => {
    expect(sectionsOf([{ title: 'T', rows: [{ kind: 'reply', text: '' }] }])).toBeUndefined();
  });

  it('parses a valid section', () => {
    expect(sectionsOf([{ title: 'T', rows: [{ kind: 'reply', text: 'a' }] }])).toEqual([
      { title: 'T', rows: [{ kind: 'reply', text: 'a', description: null, id: null }] },
    ]);
  });
});

describe('headerOf', () => {
  it('maps absent to null, rejects a link media header, and parses a display media header', () => {
    expect(headerOf(null)).toBeNull();
    expect(headerOf({ kind: 'link', url: 'https://example.test/x' })).toBeUndefined();
    expect(headerOf({ kind: 'image', url: MEDIA_REF })).toEqual({
      kind: 'image',
      url: MEDIA_REF,
      caption: null,
      filename: null,
    });
  });
});

describe('footerOf', () => {
  it('maps absent to null, a non-string or blank to undefined, and a string to itself', () => {
    expect(footerOf(undefined)).toBeNull();
    expect(footerOf(123)).toBeUndefined();
    expect(footerOf('  ')).toBeUndefined();
    expect(footerOf('note')).toBe('note');
  });
});

describe('locationOf', () => {
  it('maps absent to null and a non-record to undefined', () => {
    expect(locationOf(null)).toBeNull();
    expect(locationOf(123)).toBeUndefined();
  });

  it('rejects out-of-range coordinates and a non-string name or address', () => {
    expect(locationOf({ latitude: 91, longitude: 0 })).toBeUndefined();
    expect(locationOf({ latitude: 0, longitude: 181 })).toBeUndefined();
    expect(locationOf({ latitude: 0, longitude: 0, name: 123 })).toBeUndefined();
    expect(locationOf({ latitude: 0, longitude: 0, address: 123 })).toBeUndefined();
  });

  it('parses an in-range location with an optional name/address', () => {
    expect(locationOf({ latitude: 1.5, longitude: 2.5, name: 'Spot' })).toEqual({
      latitude: 1.5,
      longitude: 2.5,
      name: 'Spot',
      address: null,
    });
  });
});

describe('mediaOf', () => {
  it('maps absent to null and a non-array to undefined', () => {
    expect(mediaOf(null)).toBeNull();
    expect(mediaOf('x')).toBeUndefined();
  });

  it('rejects a non-record item and an unknown kind', () => {
    expect(mediaOf([123])).toBeUndefined();
    expect(mediaOf([{ kind: 'spreadsheet', url: MEDIA_REF }])).toBeUndefined();
  });

  it('rejects a file-kind source that is neither https nor the served-media ref', () => {
    expect(mediaOf([{ kind: 'image', url: 'http://example.test/x.png' }])).toBeUndefined();
    expect(mediaOf([{ kind: 'image', url: '/some/other/path' }])).toBeUndefined();
  });

  it('rejects a non-string caption and a filename on a non-document kind', () => {
    expect(mediaOf([{ kind: 'image', url: MEDIA_REF, caption: 123 }])).toBeUndefined();
    expect(mediaOf([{ kind: 'image', url: MEDIA_REF, filename: 'a.png' }])).toBeUndefined();
    expect(mediaOf([{ kind: 'document', url: MEDIA_REF, filename: 123 }])).toBeUndefined();
  });

  it('rejects a url carrying userinfo', () => {
    expect(mediaOf([{ kind: 'image', url: 'https://user@example.test/x.png' }])).toBeUndefined();
  });

  it('parses a document with a filename and an https image', () => {
    expect(mediaOf([{ kind: 'document', url: MEDIA_REF, filename: 'report.pdf' }])).toEqual([
      { kind: 'document', url: MEDIA_REF, caption: null, filename: 'report.pdf' },
    ]);
    expect(mediaOf([{ kind: 'image', url: 'https://example.test/x.png' }])).toEqual([
      { kind: 'image', url: 'https://example.test/x.png', caption: null, filename: null },
    ]);
  });
});

describe('clientMessageIdOf', () => {
  it('maps a string to itself, absent to null, and anything else to undefined', () => {
    expect(clientMessageIdOf('k-1')).toBe('k-1');
    expect(clientMessageIdOf(undefined)).toBeNull();
    expect(clientMessageIdOf(123)).toBeUndefined();
  });
});

describe('formPrefillOf', () => {
  it('maps absent to null and a non-record or non-record values to undefined', () => {
    expect(formPrefillOf(null)).toBeNull();
    expect(formPrefillOf(123)).toBeUndefined();
    expect(formPrefillOf({ values: 'x' })).toBeUndefined();
  });

  it('rejects an off-shape options map and parses a valid prefill', () => {
    expect(formPrefillOf({ values: {}, options: { f: [] } })).toBeUndefined();
    expect(formPrefillOf({ values: { a: 1 }, options: { f: [{ value: 'v' }] } })).toEqual({
      values: { a: 1 },
      options: { f: [{ value: 'v', label: null }] },
    });
    expect(
      formPrefillOf({ values: {}, options: { f: [{ value: 'v', description: '2-3 days' }] } }),
    ).toEqual({
      values: {},
      options: { f: [{ value: 'v', label: null, description: '2-3 days' }] },
    });
  });
});

describe('formUpdateOf', () => {
  it('rejects a non-record and non-record values/display', () => {
    expect(formUpdateOf(123, NO_IMAGE_SLOTS)).toBeUndefined();
    expect(formUpdateOf({ values: 'x' }, NO_IMAGE_SLOTS)).toBeUndefined();
    expect(formUpdateOf({ display: 123 }, NO_IMAGE_SLOTS)).toBeUndefined();
  });

  it('rejects an off-shape options or errors map', () => {
    expect(formUpdateOf({ options: 123 }, NO_IMAGE_SLOTS)).toBeUndefined();
    expect(formUpdateOf({ options: { f: [{ value: '' }] } }, NO_IMAGE_SLOTS)).toBeUndefined();
    expect(formUpdateOf({ options: { f: [123] } }, NO_IMAGE_SLOTS)).toBeUndefined();
    expect(
      formUpdateOf({ options: { f: [{ value: 'v', description: 7 }] } }, NO_IMAGE_SLOTS),
    ).toBeUndefined();
    expect(formUpdateOf({ errors: 123 }, NO_IMAGE_SLOTS)).toBeUndefined();
    expect(formUpdateOf({ errors: { f: 123 } }, NO_IMAGE_SLOTS)).toBeUndefined();
  });

  it('rejects a form option with a non-string label', () => {
    expect(
      formUpdateOf({ options: { f: [{ value: 'v', label: 123 }] } }, NO_IMAGE_SLOTS),
    ).toBeUndefined();
  });

  it('treats a null label or description as absent (a JSON-dumped option)', () => {
    expect(
      formUpdateOf(
        { options: { f: [{ value: 'a', label: 'A', description: null }] } },
        NO_IMAGE_SLOTS,
      )?.options,
    ).toEqual({ f: [{ value: 'a', label: 'A' }] });
    expect(
      formUpdateOf(
        { options: { f: [{ value: 'a', label: null, description: 'later' }] } },
        NO_IMAGE_SLOTS,
      )?.options,
    ).toEqual({ f: [{ value: 'a', label: null, description: 'later' }] });
    expect(
      formPrefillOf({
        values: {},
        options: { f: [{ value: 'a', label: null, description: null }] },
      }),
    ).toEqual({ values: {}, options: { f: [{ value: 'a', label: null }] } });
  });

  it('rejects a form option with a non-string non-null description', () => {
    expect(
      formUpdateOf({ options: { f: [{ value: 'v', description: 7 }] } }, NO_IMAGE_SLOTS),
    ).toBeUndefined();
    expect(
      formUpdateOf({ options: { f: [{ value: 'v', description: '  ' }] } }, NO_IMAGE_SLOTS),
    ).toBeUndefined();
  });

  it('rejects a text slot value that is not a string, number, boolean or null', () => {
    expect(formUpdateOf({ display: { total: { amount: 5 } } }, NO_IMAGE_SLOTS)).toBeUndefined();
    expect(formUpdateOf({ display: { total: ['a', 'b'] } }, NO_IMAGE_SLOTS)).toBeUndefined();
  });

  it('keeps a text slot value that is a string, number, boolean or null', () => {
    expect(
      formUpdateOf({ display: { a: 'x', b: 12.5, c: false, d: null } }, NO_IMAGE_SLOTS)?.display,
    ).toEqual({ a: 'x', b: 12.5, c: false, d: null });
  });

  it('fills every absent part with an empty default', () => {
    expect(formUpdateOf({}, NO_IMAGE_SLOTS)).toEqual({
      values: {},
      options: {},
      errors: {},
      display: {},
      images: new Map(),
    });
  });

  it('parses a populated update', () => {
    expect(
      formUpdateOf(
        { values: { a: 1 }, options: { f: [{ value: 'v' }] }, errors: { a: 'bad' } },
        NO_IMAGE_SLOTS,
      ),
    ).toEqual({
      values: { a: 1 },
      options: { f: [{ value: 'v', label: null }] },
      errors: { a: 'bad' },
      display: {},
      images: new Map(),
    });
  });

  it("moves an image slot's vetted source out of display and into images", () => {
    const slots = new Set(['chart']);
    const https = formUpdateOf({ display: { chart: 'https://a.example/2.png', total: 3 } }, slots);
    expect(https?.display).toEqual({ total: 3 });
    expect(https?.images).toEqual(new Map([['chart', 'https://a.example/2.png']]));
    expect(formUpdateOf({ display: { chart: MEDIA_REF } }, slots)?.images).toEqual(
      new Map([['chart', MEDIA_REF]]),
    );
  });

  it('reads a null or empty image-slot value as a cleared picture', () => {
    const slots = new Set(['chart']);
    expect(formUpdateOf({ display: { chart: null } }, slots)?.images).toEqual(
      new Map([['chart', null]]),
    );
    expect(formUpdateOf({ display: { chart: '' } }, slots)?.images).toEqual(
      new Map([['chart', null]]),
    );
  });

  it('refuses the whole update when an image-slot value is not an https URL or a served-media reference', () => {
    const slots = new Set(['chart']);
    for (const bad of ['http://a.example/2.png', 'img/2.png', 'https://u@a.example/2.png', 7, {}])
      expect(formUpdateOf({ display: { chart: bad } }, slots)).toBeUndefined();
  });

  it('leaves a URL in a slot no image block names as a display value', () => {
    expect(
      formUpdateOf({ display: { note: 'https://a.example/2.png' } }, new Set(['chart'])),
    ).toEqual({
      values: {},
      options: {},
      errors: {},
      display: { note: 'https://a.example/2.png' },
      images: new Map(),
    });
  });
});

describe('formReactionsOf', () => {
  it('maps absent to null and a non-record to undefined', () => {
    expect(formReactionsOf(null)).toBeNull();
    expect(formReactionsOf(123)).toBeUndefined();
  });

  it('rejects an off-shape field_changed, page_advanced, choices, or submitted', () => {
    expect(formReactionsOf({ field_changed: 123 })).toBeUndefined();
    expect(formReactionsOf({ page_advanced: 123 })).toBeUndefined();
    expect(formReactionsOf({ choices: 123 })).toBeUndefined();
    expect(formReactionsOf({ field_changed: [''] })).toBeUndefined();
    expect(formReactionsOf({ submitted: 'yes' })).toBeUndefined();
  });

  it('parses triggers and keeps an explicit submitted flag', () => {
    expect(formReactionsOf({ field_changed: ['a'], submitted: true })).toEqual({
      fieldChanged: ['a'],
      pageAdvanced: [],
      choices: [],
      submitted: true,
    });
  });
});

describe('formPagesOf', () => {
  it('maps absent to null and an empty or non-array list to undefined', () => {
    expect(formPagesOf(null)).toBeNull();
    expect(formPagesOf([])).toBeUndefined();
    expect(formPagesOf([123])).toBeUndefined();
  });

  it('rejects a page with a blank title, a missing or non-array element list, a blank or non-string field name, or an input page with no field', () => {
    expect(formPagesOf([{ title: '', elements: [{ kind: 'field', name: 'a' }] }])).toBeUndefined();
    expect(formPagesOf([{ title: 'T' }])).toBeUndefined();
    expect(formPagesOf([{ title: 'T', elements: 123 }])).toBeUndefined();
    expect(formPagesOf([{ title: 'T', elements: [{ kind: 'field', name: 123 }] }])).toBeUndefined();
    expect(formPagesOf([{ title: 'T', elements: [{ kind: 'field', name: ' ' }] }])).toBeUndefined();
    expect(formPagesOf([{ title: 'T', elements: [] }])).toBeUndefined();
    expect(formPagesOf([{ title: 'T', elements: [{ kind: 'body', text: 'x' }] }])).toBeUndefined();
  });

  it('rejects an unknown kind and an off-shape display block', () => {
    expect(
      formPagesOf([{ title: 'T', elements: [{ kind: 'field', name: 'a' }], kind: 'wizard' }]),
    ).toBeUndefined();
    expect(
      formPagesOf([{ title: 'T', elements: [123, { kind: 'field', name: 'a' }] }]),
    ).toBeUndefined();
    expect(
      formPagesOf([{ title: 'T', elements: [{ kind: 'photo' }, { kind: 'field', name: 'a' }] }]),
    ).toBeUndefined();
  });

  it('rejects a display block with a non-string text/src/alt/slot or an off-scheme image src', () => {
    expect(
      formPagesOf([
        {
          title: 'T',
          elements: [
            { kind: 'body', text: 123 },
            { kind: 'field', name: 'a' },
          ],
        },
      ]),
    ).toBeUndefined();
    expect(
      formPagesOf([
        {
          title: 'T',
          elements: [
            { kind: 'image', src: 123 },
            { kind: 'field', name: 'a' },
          ],
        },
      ]),
    ).toBeUndefined();
    expect(
      formPagesOf([
        {
          title: 'T',
          elements: [
            { kind: 'image', src: 'http://example.test/x.png' },
            { kind: 'field', name: 'a' },
          ],
        },
      ]),
    ).toBeUndefined();
    expect(
      formPagesOf([
        {
          title: 'T',
          elements: [
            { kind: 'body', alt: 123 },
            { kind: 'field', name: 'a' },
          ],
        },
      ]),
    ).toBeUndefined();
    expect(
      formPagesOf([
        {
          title: 'T',
          elements: [
            { kind: 'body', slot: 123 },
            { kind: 'field', name: 'a' },
          ],
        },
      ]),
    ).toBeUndefined();
  });

  it('allows an empty review page and parses an input page keeping its elements in order', () => {
    expect(formPagesOf([{ title: 'Review', elements: [], kind: 'review' }])).toEqual([
      { title: 'Review', elements: [], kind: 'review', buttonLabel: null },
    ]);
    expect(
      formPagesOf([
        {
          title: 'Step',
          elements: [
            { kind: 'field', name: 'a' },
            { kind: 'heading', text: 'Hi' },
            { kind: 'field', name: 'b' },
          ],
        },
      ]),
    ).toEqual([
      {
        title: 'Step',
        elements: [
          { kind: 'field', name: 'a' },
          { kind: 'heading', text: 'Hi', src: null, alt: null, slot: null },
          { kind: 'field', name: 'b' },
        ],
        kind: 'input',
        buttonLabel: null,
      },
    ]);
  });

  it('parses a page button_label and rejects a blank one', () => {
    expect(
      formPagesOf([
        { title: 'Step', elements: [{ kind: 'field', name: 'a' }], button_label: 'Send it all' },
      ]),
    ).toEqual([
      {
        title: 'Step',
        elements: [{ kind: 'field', name: 'a' }],
        kind: 'input',
        buttonLabel: 'Send it all',
      },
    ]);
    // Blank or non-string is malformed, like every other wording field.
    expect(
      formPagesOf([
        { title: 'Step', elements: [{ kind: 'field', name: 'a' }], button_label: '   ' },
      ]),
    ).toBeUndefined();
    expect(
      formPagesOf([{ title: 'Step', elements: [{ kind: 'field', name: 'a' }], button_label: 123 }]),
    ).toBeUndefined();
  });
});

describe('facetOf', () => {
  it('parses an external facet and rejects a missing ticket, a stray schema, or stray extras', () => {
    expect(facetOf('ticket-1', undefined, undefined, undefined, undefined, 'external')).toEqual({
      answerFormat: 'external',
      callbackUrl: 'ticket-1',
      schema: null,
      formData: null,
      pages: null,
    });
    expect(
      facetOf(undefined, undefined, undefined, undefined, undefined, 'external'),
    ).toBeUndefined();
    expect(
      facetOf('ticket-1', { a: 1 }, undefined, undefined, undefined, 'external'),
    ).toBeUndefined();
    expect(
      facetOf('ticket-1', undefined, { v: 1 }, undefined, undefined, 'external'),
    ).toBeUndefined();
  });

  it('parses a form facet and rejects a missing schema, a stray callback, or malformed extras', () => {
    expect(facetOf(undefined, { type: 'object' }, undefined, undefined, undefined, 'form')).toEqual(
      {
        answerFormat: 'form',
        callbackUrl: null,
        schema: { type: 'object' },
        formData: null,
        pages: null,
        reactions: null,
      },
    );
    expect(
      facetOf('t', { type: 'object' }, undefined, undefined, undefined, 'form'),
    ).toBeUndefined();
    expect(facetOf(undefined, undefined, undefined, undefined, undefined, 'form')).toBeUndefined();
    expect(
      facetOf(undefined, { type: 'object' }, 123, undefined, undefined, 'form'),
    ).toBeUndefined();
    expect(
      facetOf(undefined, { type: 'object' }, undefined, [], undefined, 'form'),
    ).toBeUndefined();
    expect(
      facetOf(undefined, { type: 'object' }, undefined, undefined, 123, 'form'),
    ).toBeUndefined();
  });

  it('parses a scalar facet and rejects any stray callback, schema, or extras on it', () => {
    expect(facetOf(undefined, undefined, undefined, undefined, undefined, 'text')).toEqual({
      answerFormat: 'text',
      callbackUrl: null,
      schema: null,
      formData: null,
      pages: null,
    });
    expect(facetOf('t', undefined, undefined, undefined, undefined, 'text')).toBeUndefined();
    expect(facetOf(undefined, { a: 1 }, undefined, undefined, undefined, 'text')).toBeUndefined();
    expect(facetOf(undefined, undefined, { v: 1 }, undefined, undefined, 'text')).toBeUndefined();
  });
});
