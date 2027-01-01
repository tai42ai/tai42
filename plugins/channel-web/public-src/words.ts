/**
 * The texts a visitor reads when something cannot be done, by their codes.
 *
 * The chat page door resolves every one for the conversation and writes them onto `#root`
 * as `data-words`: a JSON object, code → its text, the text's language and the token it
 * counts by. The page holds none of its own, so a page without them, or without the one it
 * draws, throws.
 */

/** The codes this page draws. */
export type ReplyCode =
  | 'session_ended'
  | 'wrong_site'
  | 'not_listening'
  | 'busy'
  | 'not_switched_on'
  | 'too_long'
  | 'not_sent'
  | 'failed'
  | 'attachment_gone'
  | 'entry_refused'
  | 'subject_message'
  | 'subject_answer'
  | 'subject_form'
  | 'subject_request'
  | 'upload_too_large'
  | 'upload_type_not_supported'
  | 'upload_store_unavailable'
  | 'upload_failed'
  | 'upload_offline'
  | 'attachments_limit'
  | 'message_unavailable'
  | 'message_too_long'
  | 'form_malformed'
  | 'unreachable'
  | 'partly_unavailable'
  | 'answer_rejected'
  | 'answer_rejected_final'
  | 'form_update_failed'
  | 'network_error'
  | 'question_unavailable'
  | 'question_already_answered'
  | 'question_closed'
  | 'question_expired'
  | 'field_required'
  | 'field_type_integer'
  | 'field_type_number'
  | 'field_type_boolean'
  | 'field_type_array'
  | 'field_type_string'
  | 'field_type_other'
  | 'field_format_email'
  | 'field_format_date'
  | 'field_format_time'
  | 'field_format_date_time'
  | 'field_format_datetime_local'
  | 'field_pattern'
  | 'field_other'
  | 'field_min_length'
  | 'field_max_length'
  | 'field_minimum'
  | 'field_maximum'
  | 'field_min_items'
  | 'field_max_items'
  | 'field_enum'
  | 'field_min_date'
  | 'field_max_date'
  | 'field_date_unavailable'
  | 'field_range_order'
  | 'field_range_order_time'
  | 'field_range_span'
  | 'field_range_span_min'
  | 'field_range_span_max';

/** One text by the plural category of the number it counts. */
type PluralForms = { readonly other: string } & Readonly<
  Partial<Record<Intl.LDMLPluralRule, string>>
>;

interface ReplyTemplate {
  readonly text: string | PluralForms;
  readonly locale: string;
  readonly plural_token: string | null;
}

/** The replies read off a page's `#root`, once per element. */
const readReplies = new WeakMap<HTMLElement, Readonly<Record<string, ReplyTemplate>>>();

function replies(): Readonly<Record<string, ReplyTemplate>> {
  const root = document.getElementById('root');
  if (root === null) throw new Error('the chat page has no #root element to read its replies from');
  let held = readReplies.get(root);
  if (held === undefined) {
    const raw = root.dataset.words;
    if (raw === undefined) throw new Error('the chat page shell carries no data-words');
    held = JSON.parse(raw) as Readonly<Record<string, ReplyTemplate>>;
    readReplies.set(root, held);
  }
  return held;
}

/** The text of `code`, each `{token}` mark filled from `values`. The blank an empty value
 * leaves at its end is taken off. */
export function replyText(
  code: ReplyCode,
  values: Readonly<Record<string, string | number>> = {},
): string {
  const template = replies()[code];
  if (template === undefined) throw new Error(`the chat page carries no reply ${code}`);
  const { text, locale, plural_token: counted } = template;
  let chosen: string;
  if (typeof text === 'string') chosen = text;
  else {
    const count = counted === null ? undefined : values[counted];
    if (typeof count !== 'number') throw new Error(`the reply ${code} was given no count`);
    chosen = text[new Intl.PluralRules(locale).select(count)] ?? text.other;
  }
  return chosen
    .replace(/\{(\w+)\}/g, (_mark, token: string) => {
      const value = values[token];
      if (value === undefined) throw new Error(`the reply ${code} was given no ${token}`);
      return String(value);
    })
    .trimEnd();
}

/** `text` with every `{token}` replaced by `value`: a plain split/join, never a pattern
 * replace (whose replacement string would read `$&`/`$1`). */
export function fillToken(text: string, token: string, value: string): string {
  return text.split(`{${token}}`).join(value);
}
