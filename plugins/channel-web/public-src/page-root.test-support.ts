import type { ReplyCode } from '@/words';

type Replies = Record<
  ReplyCode,
  { text: string | Record<string, string>; locale: string; plural_token: string | null }
>;

/** What the page door writes for a route that sets no text of its own. */
const BUILT_IN_REPLIES: Replies = {
  session_ended: {
    text: 'Your chat session ended — reload the page to start a new one.',
    locale: 'en',
    plural_token: null,
  },
  wrong_site: {
    text: 'This chat only works on the site it belongs to.',
    locale: 'en',
    plural_token: null,
  },
  not_listening: {
    text: "This chat isn't available — there's no one listening on the other end.",
    locale: 'en',
    plural_token: null,
  },
  busy: {
    text: "I'm getting a lot of messages right now — give me a minute and send that again.",
    locale: 'en',
    plural_token: null,
  },
  not_switched_on: {
    text: 'Chat is not switched on for this deployment.',
    locale: 'en',
    plural_token: null,
  },
  too_long: {
    text: '{subject} is too long to send — try again with a shorter one.',
    locale: 'en',
    plural_token: null,
  },
  not_sent: {
    text: "{subject} couldn't be sent.",
    locale: 'en',
    plural_token: null,
  },
  failed: {
    text: "Something went wrong — that didn't get through. Try again.",
    locale: 'en',
    plural_token: null,
  },
  attachment_gone: {
    text: 'That attachment is no longer available — attach it again to send it.',
    locale: 'en',
    plural_token: null,
  },
  entry_refused: {
    text: 'This chat is private. Open it from the link you were given.',
    locale: 'en',
    plural_token: null,
  },
  subject_message: {
    text: 'That message',
    locale: 'en',
    plural_token: null,
  },
  subject_answer: {
    text: 'That answer',
    locale: 'en',
    plural_token: null,
  },
  subject_form: {
    text: 'That form',
    locale: 'en',
    plural_token: null,
  },
  subject_request: {
    text: 'That request',
    locale: 'en',
    plural_token: null,
  },
  upload_too_large: {
    text: 'That file is too large.',
    locale: 'en',
    plural_token: null,
  },
  upload_type_not_supported: {
    text: 'That file type is not supported.',
    locale: 'en',
    plural_token: null,
  },
  upload_store_unavailable: {
    text: "Attachments aren't available right now.",
    locale: 'en',
    plural_token: null,
  },
  upload_failed: {
    text: 'Upload failed — tap to retry.',
    locale: 'en',
    plural_token: null,
  },
  upload_offline: {
    text: "You're offline — the upload will retry when you reconnect.",
    locale: 'en',
    plural_token: null,
  },
  attachments_limit: {
    text: {
      one: 'You can attach up to {max} file per message.',
      other: 'You can attach up to {max} files per message.',
    },
    locale: 'en',
    plural_token: 'max',
  },
  message_unavailable: {
    text: 'This message is unavailable.',
    locale: 'en',
    plural_token: null,
  },
  message_too_long: {
    text: 'You have reached the message length limit',
    locale: 'en',
    plural_token: null,
  },
  form_malformed: {
    text: 'This form is malformed: {detail}',
    locale: 'en',
    plural_token: null,
  },
  unreachable: {
    text: "We can't reach the conversation right now — it will reconnect on its own.",
    locale: 'en',
    plural_token: null,
  },
  partly_unavailable: {
    text: "Part of this conversation couldn't be shown.",
    locale: 'en',
    plural_token: null,
  },
  answer_rejected: {
    text: "Sorry, that didn't match what the question expects. {reason} Please try again.",
    locale: 'en',
    plural_token: null,
  },
  answer_rejected_final: {
    text: "Sorry, that answer wasn't accepted and this question is now closed. {reason}",
    locale: 'en',
    plural_token: null,
  },
  form_update_failed: {
    text: 'Sorry, this form could not be updated right now. Please try again.',
    locale: 'en',
    plural_token: null,
  },
  network_error: {
    text: 'Network error, please try again.',
    locale: 'en',
    plural_token: null,
  },
  question_unavailable: {
    text: 'This question is no longer available.',
    locale: 'en',
    plural_token: null,
  },
  question_already_answered: {
    text: 'This interaction has already been answered.',
    locale: 'en',
    plural_token: null,
  },
  question_closed: {
    text: 'This question is closed and takes no more answers.',
    locale: 'en',
    plural_token: null,
  },
  question_expired: {
    text: 'That question expired.',
    locale: 'en',
    plural_token: null,
  },
  field_required: {
    text: 'This field is required',
    locale: 'en',
    plural_token: null,
  },
  field_type_integer: {
    text: 'Enter a whole number',
    locale: 'en',
    plural_token: null,
  },
  field_type_number: {
    text: 'Enter a number',
    locale: 'en',
    plural_token: null,
  },
  field_type_boolean: {
    text: 'Choose yes or no',
    locale: 'en',
    plural_token: null,
  },
  field_type_array: {
    text: 'Choose from the offered options',
    locale: 'en',
    plural_token: null,
  },
  field_type_string: {
    text: 'Enter text',
    locale: 'en',
    plural_token: null,
  },
  field_type_other: {
    text: 'Enter a value of the expected kind',
    locale: 'en',
    plural_token: null,
  },
  field_format_email: {
    text: 'Enter a valid email address',
    locale: 'en',
    plural_token: null,
  },
  field_format_date: {
    text: 'Enter a date as YYYY-MM-DD',
    locale: 'en',
    plural_token: null,
  },
  field_format_time: {
    text: 'Enter a time as HH:MM',
    locale: 'en',
    plural_token: null,
  },
  field_format_date_time: {
    text: 'Enter a date and time with its time zone',
    locale: 'en',
    plural_token: null,
  },
  field_format_datetime_local: {
    text: 'Enter a date and a time',
    locale: 'en',
    plural_token: null,
  },
  field_pattern: {
    text: 'This value is not in the expected form',
    locale: 'en',
    plural_token: null,
  },
  field_other: {
    text: 'Not an accepted value',
    locale: 'en',
    plural_token: null,
  },
  field_min_length: {
    text: {
      one: 'Enter at least {min} character',
      other: 'Enter at least {min} characters',
    },
    locale: 'en',
    plural_token: 'min',
  },
  field_max_length: {
    text: {
      one: 'Enter at most {max} character',
      other: 'Enter at most {max} characters',
    },
    locale: 'en',
    plural_token: 'max',
  },
  field_minimum: {
    text: 'Enter a number of at least {min}',
    locale: 'en',
    plural_token: null,
  },
  field_maximum: {
    text: 'Enter a number of at most {max}',
    locale: 'en',
    plural_token: null,
  },
  field_min_items: {
    text: {
      one: 'Choose at least {min} option',
      other: 'Choose at least {min} options',
    },
    locale: 'en',
    plural_token: 'min',
  },
  field_max_items: {
    text: {
      one: 'Choose at most {max} option',
      other: 'Choose at most {max} options',
    },
    locale: 'en',
    plural_token: 'max',
  },
  field_enum: {
    text: 'Choose one of the offered options',
    locale: 'en',
    plural_token: null,
  },
  field_min_date: {
    text: 'Choose a date on or after {min}',
    locale: 'en',
    plural_token: null,
  },
  field_max_date: {
    text: 'Choose a date on or before {max}',
    locale: 'en',
    plural_token: null,
  },
  field_date_unavailable: {
    text: 'That date is unavailable, choose another',
    locale: 'en',
    plural_token: null,
  },
  field_range_order: {
    text: 'The end date must be on or after the start date',
    locale: 'en',
    plural_token: null,
  },
  field_range_order_time: {
    text: 'The end time must be on or after the start time',
    locale: 'en',
    plural_token: null,
  },
  field_range_span: {
    text: 'Choose between {min} and {max} days',
    locale: 'en',
    plural_token: null,
  },
  field_range_span_min: {
    text: {
      one: 'Choose at least {min} day',
      other: 'Choose at least {min} days',
    },
    locale: 'en',
    plural_token: 'min',
  },
  field_range_span_max: {
    text: {
      one: 'Choose at most {max} day',
      other: 'Choose at most {max} days',
    },
    locale: 'en',
    plural_token: 'max',
  },
};

/** A route's own texts, in English unless a case names their language. */
export type RouteReplies = Partial<Record<ReplyCode, string | Record<string, string>>>;

/** The mount the page door serves, in the place of the one there is: the replies, the route's
 * `own` among them, and the `data` a case names. */
export function mountPageRoot(
  data: Readonly<Record<string, string>> = {},
  own: RouteReplies = {},
  locale = 'en',
): HTMLElement {
  document.getElementById('root')?.remove();
  const replies: Replies = { ...BUILT_IN_REPLIES };
  for (const [code, text] of Object.entries(own)) {
    const known = code as ReplyCode;
    replies[known] = { ...replies[known], text, locale };
  }
  const root = document.createElement('div');
  root.id = 'root';
  root.dataset.words = JSON.stringify(replies);
  for (const [name, value] of Object.entries(data)) root.dataset[name] = value;
  document.body.append(root);
  return root;
}
