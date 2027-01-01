import { checkFormAnswer, FORM_ERROR_WORDS, type JsonSchema } from '@tai42/studio-sdk';
import { describe, expect, it } from 'vitest';

import { formErrorWords } from '@/form-error-words';
import { mountPageRoot, type RouteReplies } from '@/page-root.test-support';

/** What a person reads for `value` in a field of the shape `field`. */
function said(field: JsonSchema, value: unknown): string | undefined {
  const schema: JsonSchema = { type: 'object', properties: { a: field }, required: ['a'] };
  return checkFormAnswer(schema, { a: value }, { errorWords: formErrorWords }).errors.a;
}

const TEXT = { type: 'string' } as const;
const NUMBER = { type: 'number' } as const;
const LIST = { type: 'array', items: { type: 'string', enum: ['x', 'y', 'z'] } } as const;

const FAULTS: [string, JsonSchema, unknown, string, RouteReplies, string][] = [
  ['required', TEXT, undefined, 'This field is required', { field_required: 'Pflicht' }, 'Pflicht'],
  [
    'min_length',
    { ...TEXT, minLength: 2 },
    'a',
    'Enter at least 2 characters',
    { field_min_length: { one: 'Ab {min} Zeichen.', other: 'Mindestens {min} Zeichen.' } },
    'Mindestens 2 Zeichen.',
  ],
  [
    'max_length',
    { ...TEXT, maxLength: 1 },
    'ab',
    'Enter at most 1 character',
    { field_max_length: { one: 'Nur {max} Zeichen.', other: 'Bis {max} Zeichen.' } },
    'Nur 1 Zeichen.',
  ],
  [
    'minimum',
    { ...NUMBER, minimum: 3 },
    2,
    'Enter a number of at least 3',
    { field_minimum: 'Ab {min}.' },
    'Ab 3.',
  ],
  [
    'exclusive_minimum',
    { ...NUMBER, exclusiveMinimum: 3 },
    3,
    'Not an accepted value',
    { field_other: 'Nicht erlaubt.' },
    'Nicht erlaubt.',
  ],
  [
    'maximum',
    { ...NUMBER, maximum: 3 },
    4,
    'Enter a number of at most 3',
    { field_maximum: 'Bis {max}.' },
    'Bis 3.',
  ],
  [
    'type',
    { type: 'integer' },
    1.5,
    'Enter a whole number',
    { field_type_integer: 'Eine ganze Zahl.' },
    'Eine ganze Zahl.',
  ],
  [
    'pattern',
    { ...TEXT, pattern: '^a$' },
    'b',
    'This value is not in the expected form',
    { field_pattern: 'Falsche Form.' },
    'Falsche Form.',
  ],
  [
    'format',
    { ...TEXT, format: 'email' },
    'b',
    'Enter a valid email address',
    { field_format_email: 'Keine Adresse.' },
    'Keine Adresse.',
  ],
  [
    'enum',
    { ...TEXT, enum: ['x', 'y'] },
    'b',
    'Choose one of the offered options',
    { field_enum: 'Bitte wählen.' },
    'Bitte wählen.',
  ],
  [
    'min_items',
    { ...LIST, minItems: 2 },
    ['x'],
    'Choose at least 2 options',
    { field_min_items: { other: 'Mindestens {min}.' } },
    'Mindestens 2.',
  ],
  [
    'max_items',
    { ...LIST, maxItems: 1 },
    ['x', 'y'],
    'Choose at most 1 option',
    { field_max_items: { other: 'Höchstens {max}.' } },
    'Höchstens 1.',
  ],
  [
    'min_date',
    { ...TEXT, format: 'date', minDate: '2030-01-02' },
    '2030-01-01',
    'Choose a date on or after 2030-01-02',
    { field_min_date: 'Ab {min}.' },
    'Ab 2030-01-02.',
  ],
  [
    'max_date',
    { ...TEXT, format: 'date', maxDate: '2030-01-02' },
    '2030-01-03',
    'Choose a date on or before 2030-01-02',
    { field_max_date: 'Bis {max}.' },
    'Bis 2030-01-02.',
  ],
  [
    'date_unavailable',
    { ...TEXT, format: 'date', unavailableDates: ['2030-01-02'] },
    '2030-01-02',
    'That date is unavailable, choose another',
    { field_date_unavailable: 'Belegt.' },
    'Belegt.',
  ],
];

describe('the text of a field the form refuses', () => {
  it.each(FAULTS)('%s: the built-in one', (_kind, field, value, builtIn) => {
    expect(said(field, value)).toBe(builtIn);
  });

  it.each(FAULTS)("%s: the route's own, in its language", (...fault) => {
    const [, field, value, , own, text] = fault;
    mountPageRoot({}, own, 'de');
    expect(said(field, value)).toBe(text);
  });

  it.each([
    [{ minDays: 2, maxDays: 3 }, '2030-01-01', 'Choose between 2 and 3 days'],
    [{ minDays: 2 }, '2030-01-01', 'Choose at least 2 days'],
    [{ maxDays: 1 }, '2030-01-04', 'Choose at most 1 day'],
    [{}, '2029-12-31', 'The end date must be on or after the start date'],
  ])('a range of %j that ends %s', (span, to, text) => {
    const date = { type: 'string', format: 'date' } as const;
    const schema: JsonSchema = {
      type: 'object',
      properties: { from: date, to: { ...date, rangeStart: 'from', ...span } },
    };
    const { errors } = checkFormAnswer(
      schema,
      { from: '2030-01-01', to },
      { errorWords: formErrorWords },
    );
    expect(errors.to).toBe(text);
  });

  it.each([
    ['date', 'Enter a date as YYYY-MM-DD'],
    ['time', 'Enter a time as HH:MM'],
    ['datetime-local', 'Enter a date and a time'],
    ['number', 'Enter a number'],
  ] as const)('a %s typed in part', (input, text) => {
    expect(formErrorWords.unfinished({ input })).toBe(text);
  });

  it("keeps the form's own sentence for a fault no reply names", () => {
    expect(formErrorWords.blank_key).toBe(FORM_ERROR_WORDS.blank_key);
  });
});
