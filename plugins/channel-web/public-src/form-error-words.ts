/**
 * What a visitor reads under a field whose value the form refuses: the reply the platform's
 * own check of the answer gives for the same fault. A field's own `invalid` / `required`
 * words come before it, and a fault the platform has no reply for keeps the form's sentence.
 */
import type { FormErrorValues, FormErrorWords } from '@tai42/studio-sdk';
import { FORM_ERROR_WORDS } from '@tai42/studio-sdk';

import { type ReplyCode, replyText } from '@/words';

const TYPES: Readonly<Record<FormErrorValues['type']['type'], ReplyCode>> = {
  string: 'field_type_string',
  integer: 'field_type_integer',
  number: 'field_type_number',
  boolean: 'field_type_boolean',
  array: 'field_type_array',
  object: 'field_type_other',
};

const FORMATS: Readonly<Record<FormErrorValues['format']['format'], ReplyCode>> = {
  email: 'field_format_email',
  date: 'field_format_date',
  time: 'field_format_time',
  'date-time': 'field_format_date_time',
  uri: 'field_pattern',
  uuid: 'field_pattern',
};

const UNFINISHED: Readonly<Record<FormErrorValues['unfinished']['input'], ReplyCode>> = {
  date: 'field_format_date',
  time: 'field_format_time',
  'datetime-local': 'field_format_datetime_local',
  number: 'field_type_number',
};

function rangeSpan({ min, max }: FormErrorValues['range_span']): string {
  if (min !== undefined && max !== undefined) return replyText('field_range_span', { min, max });
  if (min !== undefined) return replyText('field_range_span_min', { min });
  if (max !== undefined) return replyText('field_range_span_max', { max });
  throw new Error('a range outside its span was given neither bound');
}

const other = (): string => replyText('field_other');
const pattern = (): string => replyText('field_pattern');

export const formErrorWords: FormErrorWords = {
  ...FORM_ERROR_WORDS,
  required: () => replyText('field_required'),
  type: ({ type }) => replyText(TYPES[type]),
  const: other,
  enum: () => replyText('field_enum'),
  variant: other,
  format: ({ format }) => replyText(FORMATS[format]),
  pattern,
  invalid_pattern: pattern,
  min_length: ({ min }) => replyText('field_min_length', { min }),
  max_length: ({ max }) => replyText('field_max_length', { max }),
  minimum: ({ min }) => replyText('field_minimum', { min }),
  exclusive_minimum: other,
  maximum: ({ max }) => replyText('field_maximum', { max }),
  integer_range: other,
  min_items: ({ min }) => replyText('field_min_items', { min }),
  max_items: ({ max }) => replyText('field_max_items', { max }),
  min_date: ({ min }) => replyText('field_min_date', { min }),
  max_date: ({ max }) => replyText('field_max_date', { max }),
  date_unavailable: () => replyText('field_date_unavailable'),
  range_order: ({ by }) =>
    replyText(by === 'time' ? 'field_range_order_time' : 'field_range_order'),
  range_span: rangeSpan,
  unfinished: ({ input }) => replyText(UNFINISHED[input]),
};
