/**
 * The raw-JSON → typed-field validators the reducer folds a frame through. Each one
 * turns an untrusted wire value into a typed field, `null` for a legitimately absent
 * one, or `undefined` for an off-shape one that taints the whole frame — so a
 * malformed frame is surfaced rather than rendered as a blank or unsafe entry.
 */
import { isRecord } from '@/guards';
import type {
  AnswerFormat,
  CardOption,
  DisplayBlock,
  DisplayBlockKind,
  DisplayText,
  FormOptionData,
  FormPage,
  FormPageElement,
  FormPrefill,
  FormReactions,
  FormUpdate,
  LocationPoint,
  MediaItem,
  MediaKind,
  MessageReaction,
  OptionSection,
  QuestionFacet,
  ReplyOption,
} from '@/transcript-model';

export function parseJson(data: string): Record<string, unknown> | null {
  if (!data) return null;
  try {
    const parsed: unknown = JSON.parse(data);
    return isRecord(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/** A wire timestamp the transcript can order and label by. A value that does not
 * parse makes its whole frame malformed — grouping and countdowns read these, and
 * a silently unparsable one would render as an "Invalid Date" divider. */
export function isTimestamp(value: unknown): value is string {
  return typeof value === 'string' && Number.isFinite(Date.parse(value));
}

export function optionsOf(raw: unknown): readonly string[] | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!Array.isArray(raw) || !raw.every((option) => typeof option === 'string')) return undefined;
  return raw;
}

/** An optional non-blank secondary label (a reply option's `description`): a
 * string when present, `null` when absent, `undefined` (malformed) otherwise. */
function secondaryLabelOf(raw: unknown): string | null | undefined {
  if (raw === undefined) return null;
  if (typeof raw !== 'string' || raw.trim() === '') return undefined;
  return raw;
}

/** One reply option: a `reply` kind, a non-blank `text`, and an optional non-blank
 * `description` and `id`. `undefined` on anything off-shape. */
function replyOptionOf(raw: unknown): ReplyOption | undefined {
  if (!isRecord(raw) || raw.kind !== 'reply') return undefined;
  const { text } = raw;
  if (typeof text !== 'string' || text.trim() === '') return undefined;
  const description = secondaryLabelOf(raw.description);
  if (description === undefined) return undefined;
  const id = secondaryLabelOf(raw.id);
  if (id === undefined) return undefined;
  return { kind: 'reply', text, description, id };
}

/** One card option: a reply chip (a tap submits its text) or a link action (a tap
 * opens its absolute `http(s):` url). `undefined` on anything off-shape. */
function cardOptionOf(raw: unknown): CardOption | undefined {
  if (!isRecord(raw)) return undefined;
  if (raw.kind === 'link') {
    const { label, url } = raw;
    if (typeof label !== 'string' || label.trim() === '') return undefined;
    if (!isAbsoluteUrl(url, ['http:', 'https:'])) return undefined;
    return { kind: 'link', label, url };
  }
  return replyOptionOf(raw);
}

/** The flat option list on a card: absent (`null`), or a NON-EMPTY list whose
 * every entry is a valid reply/link option. An empty list is a control row with no
 * controls, and one off-shape entry taints the whole list: `undefined` says
 * malformed. */
export function cardOptionsOf(raw: unknown): readonly CardOption[] | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const options: CardOption[] = [];
  for (const one of raw) {
    const option = cardOptionOf(one);
    if (option === undefined) return undefined;
    options.push(option);
  }
  return options;
}

/** One section of a sectioned list: a non-blank `title` and a NON-EMPTY list of
 * reply rows. `undefined` on anything off-shape. */
function sectionOf(raw: unknown): OptionSection | undefined {
  if (!isRecord(raw)) return undefined;
  const { title, rows } = raw;
  if (typeof title !== 'string' || title.trim() === '') return undefined;
  if (!Array.isArray(rows) || rows.length === 0) return undefined;
  const parsed: ReplyOption[] = [];
  for (const one of rows) {
    const row = replyOptionOf(one);
    if (row === undefined) return undefined;
    parsed.push(row);
  }
  return { title, rows: parsed };
}

/** The sectioned option list on a card: absent (`null`), or a NON-EMPTY list whose
 * every section validates. `undefined` says malformed. */
export function sectionsOf(raw: unknown): readonly OptionSection[] | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const sections: OptionSection[] = [];
  for (const one of raw) {
    const section = sectionOf(one);
    if (section === undefined) return undefined;
    sections.push(section);
  }
  return sections;
}

/** The card's media header: absent (`null`), or a single DISPLAY-media item — a
 * `link` header is off-contract (an anchor is content, not a header). `undefined`
 * says malformed. */
export function headerOf(raw: unknown): MediaItem | null | undefined {
  if (raw === null || raw === undefined) return null;
  const item = mediaItemOf(raw);
  if (item === undefined || item.kind === 'link') return undefined;
  return item;
}

/** The card's footer line: absent (`null`), or a non-blank string. `undefined`
 * says malformed. */
export function footerOf(raw: unknown): string | null | undefined {
  if (raw === undefined) return null;
  if (typeof raw !== 'string' || raw.trim() === '') return undefined;
  return raw;
}

/** A coordinate constrained to `[min, max]`, finite. */
function coordinateOf(raw: unknown, min: number, max: number): number | undefined {
  if (typeof raw !== 'number' || !Number.isFinite(raw) || raw < min || raw > max) return undefined;
  return raw;
}

/** A shared location: absent (`null`), or finite in-range coordinates plus an
 * optional non-blank name/address. `undefined` says malformed. */
export function locationOf(raw: unknown): LocationPoint | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!isRecord(raw)) return undefined;
  const latitude = coordinateOf(raw.latitude, -90, 90);
  const longitude = coordinateOf(raw.longitude, -180, 180);
  if (latitude === undefined || longitude === undefined) return undefined;
  const name = secondaryLabelOf(raw.name);
  if (name === undefined) return undefined;
  const address = secondaryLabelOf(raw.address);
  if (address === undefined) return undefined;
  return { latitude, longitude, name, address };
}

/** An absolute URL whose scheme is one of `protocols` (each spelled WITH its
 * trailing colon, as `URL.protocol` returns it). A relative or wrong-scheme value
 * is refused — an image source is constrained to `https:`, a link to `http(s):` —
 * and a URL carrying a `user@` authority (userinfo) is refused too, so nothing but
 * a vetted absolute URL ever reaches an `src` or `href`. */
function isAbsoluteUrl(value: unknown, protocols: readonly string[]): value is string {
  if (typeof value !== 'string') return false;
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return false;
  }
  if (parsed.username !== '' || parsed.password !== '') return false;
  return protocols.includes(parsed.protocol);
}

/** A card attachment's caption: the wire carries a string or omits it. Any other
 * spelling (a non-string, an explicit null) is a frame this page will not render:
 * `undefined` says malformed, `null` says the caption is absent. */
function captionOf(raw: unknown): string | null | undefined {
  if (raw === undefined) return null;
  return typeof raw === 'string' ? raw : undefined;
}

/** A document's suggested download filename: the wire carries a non-blank string
 * or omits it (a blank name is no name — the server never sends one). Any other
 * spelling is malformed (`undefined`); an absent one is `null`. */
function filenameOf(raw: unknown): string | null | undefined {
  if (raw === undefined) return null;
  if (typeof raw !== 'string' || raw.trim() === '') return undefined;
  return raw;
}

/** The file media kinds — a fetchable body constrained to an absolute `https:`
 * source or the platform's same-origin served-media reference (an `image`,
 * `document`, `video`, or `audio`), as opposed to a `link` anchor which the human
 * clicks through (`http(s):`). */
const FILE_MEDIA_KINDS: ReadonlySet<string> = new Set<MediaKind>([
  'image',
  'document',
  'video',
  'audio',
]);

/** The platform's served-media reference exactly as the server mints it: the
 * root-relative served route followed by one 43-character stored-media id and
 * nothing else. Same-origin by construction, so it is as safe a source as an
 * absolute `https:` one; any other relative path is refused. */
const SERVED_MEDIA_REF = /^\/api\/interactions\/media\/[A-Za-z0-9_-]{43}$/;

function isServedMediaRef(value: unknown): value is string {
  return typeof value === 'string' && SERVED_MEDIA_REF.test(value);
}

/** A source the widget may fetch a file body from (an image, document, video or audio
 * `src`): an absolute `https:` URL or the same-origin served-media reference. */
function isFileSource(value: unknown): value is string {
  return isAbsoluteUrl(value, ['https:']) || isServedMediaRef(value);
}

/** One media attachment, validated: a known kind, a vetted source (a
 * scheme-appropriate absolute URL, or for a file kind the same-origin served-media
 * reference), an optional string caption, and a `filename` that rides a `document`
 * ONLY (present on any other kind is off-contract and malformed). `undefined` on
 * anything off-shape. */
function mediaItemOf(raw: unknown): MediaItem | undefined {
  if (!isRecord(raw)) return undefined;
  const { kind, url } = raw;
  if (typeof kind !== 'string' || (!FILE_MEDIA_KINDS.has(kind) && kind !== 'link'))
    return undefined;
  if (kind === 'link') {
    if (!isAbsoluteUrl(url, ['http:', 'https:'])) return undefined;
  } else if (!isFileSource(url)) {
    return undefined;
  }
  const caption = captionOf(raw.caption);
  if (caption === undefined) return undefined;
  const filename = filenameOf(raw.filename);
  if (filename === undefined) return undefined;
  // A filename names a download the medium offers, which only a document has.
  if (filename !== null && kind !== 'document') return undefined;
  return { kind: kind as MediaKind, url, caption, filename };
}

/** The card's attachments: absent, or a list whose every item validates. One
 * off-shape item taints the whole list — `undefined` says malformed. */
export function mediaOf(raw: unknown): readonly MediaItem[] | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!Array.isArray(raw)) return undefined;
  const items: MediaItem[] = [];
  for (const one of raw) {
    const item = mediaItemOf(one);
    if (item === undefined) return undefined;
    items.push(item);
  }
  return items;
}

/** The sender's own idempotency key, echoed onto their message. The wire carries
 * the key as a string or omits it entirely — the key is the sender's, so the
 * server never invents one. Any other spelling (a non-string, an explicit null) is
 * a frame this page will not render: `undefined` says malformed. */
export function clientMessageIdOf(raw: unknown): string | null | undefined {
  if (typeof raw === 'string') return raw;
  return raw === undefined ? null : undefined;
}

/** The id a reaction names a message by: a non-blank string. `undefined` says malformed. */
export function messageIdOf(raw: unknown): string | undefined {
  return typeof raw === 'string' && raw.trim() !== '' ? raw : undefined;
}

/** One reaction: the message it sits on, whose it is, a non-blank emoji, and whether it was
 * taken off. `undefined` on anything off-shape. */
export function messageReactionOf(payload: Record<string, unknown>): MessageReaction | undefined {
  const { direction, emoji, removed } = payload;
  const messageId = messageIdOf(payload.message_id);
  if (messageId === undefined) return undefined;
  if (direction !== 'in' && direction !== 'out') return undefined;
  if (typeof emoji !== 'string' || emoji.trim() === '') return undefined;
  if (typeof removed !== 'boolean') return undefined;
  return { messageId, direction, emoji, removed };
}

/** An optional option member that a JSON dump may carry as `null`: `null` and absent
 * both mean absent (`null`); otherwise the {@link secondaryLabelOf} rule. */
function optionalMemberOf(raw: unknown): string | null | undefined {
  return raw === null ? null : secondaryLabelOf(raw);
}

/** One per-send form option: a non-blank string `value`, an optional non-blank
 * `label` (absent or `null` → `null`) and an optional non-blank second-line
 * `description` (absent or `null` → not carried). `undefined` on anything off-shape. */
function formOptionOf(raw: unknown): FormOptionData | undefined {
  if (!isRecord(raw)) return undefined;
  const { value } = raw;
  if (typeof value !== 'string' || value.trim() === '') return undefined;
  const label = optionalMemberOf(raw.label);
  if (label === undefined) return undefined;
  const description = optionalMemberOf(raw.description);
  if (description === undefined) return undefined;
  return description === null ? { value, label } : { value, label, description };
}

/** A map of property name → its NON-EMPTY per-send choice list (the shape carried by
 * `formData.options` and by a reaction update's `options`): absent → `{}`; an object whose
 * every value is a non-empty list of valid options → the parsed map; `undefined` (malformed)
 * on anything off-shape (an empty list is a control with no controls). */
function optionsMapOf(raw: unknown): Record<string, readonly FormOptionData[]> | undefined {
  if (raw === undefined) return {};
  if (!isRecord(raw)) return undefined;
  const parsed: Record<string, readonly FormOptionData[]> = {};
  for (const [name, list] of Object.entries(raw)) {
    if (!Array.isArray(list) || list.length === 0) return undefined;
    const choices: FormOptionData[] = [];
    for (const one of list) {
      const option = formOptionOf(one);
      if (option === undefined) return undefined;
      choices.push(option);
    }
    parsed[name] = choices;
  }
  return parsed;
}

/** A map of field name → a string message (a reaction update's `errors`): absent → `{}`;
 * an object whose every value is a string → the parsed map; `undefined` (malformed) on
 * anything off-shape. */
function stringMapOf(raw: unknown): Record<string, string> | undefined {
  if (raw === undefined) return {};
  if (!isRecord(raw)) return undefined;
  const parsed: Record<string, string> = {};
  for (const [name, value] of Object.entries(raw)) {
    if (typeof value !== 'string') return undefined;
    parsed[name] = value;
  }
  return parsed;
}

/** A form question's per-send enrichment: absent (`null`), or a `{values, options}`
 * record whose `values` is an object and whose `options` maps each property to a
 * NON-EMPTY list of valid options. One off-shape entry taints the whole frame:
 * `undefined` says malformed. */
export function formPrefillOf(raw: unknown): FormPrefill | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!isRecord(raw)) return undefined;
  const { values, options } = raw;
  if (!isRecord(values)) return undefined;
  const parsed = optionsMapOf(options);
  if (parsed === undefined) return undefined;
  return { values, options: parsed };
}

/** The validated form update a reaction door returned (its `{data}` payload): `values`
 * sets fields, `options` replaces option-bearing fields' choice lists, `errors` carries
 * per-field messages, `display` fills display slots. Each is absent → empty. A `display`
 * entry keyed by one of `imageSlots` (the slots the form's image blocks name) moves to
 * `images`, vetted as an image block's own `src`: `null` or `''` clears the picture, any
 * other value that is not a {@link isFileSource} source makes the whole update malformed.
 * Any other entry is a text slot's value: a string, number, boolean or `null`, else the
 * whole update is malformed.
 * `undefined` (malformed) on anything off-shape — the caller then raises LOUDLY rather than
 * applying a half-understood change. */
export function formUpdateOf(
  raw: unknown,
  imageSlots: ReadonlySet<string>,
): FormUpdate | undefined {
  if (!isRecord(raw)) return undefined;
  const values = raw.values === undefined ? {} : raw.values;
  if (!isRecord(values)) return undefined;
  const options = optionsMapOf(raw.options);
  if (options === undefined) return undefined;
  const errors = stringMapOf(raw.errors);
  if (errors === undefined) return undefined;
  const rawDisplay = raw.display === undefined ? {} : raw.display;
  if (!isRecord(rawDisplay)) return undefined;
  const display: Record<string, DisplayText> = {};
  const images = new Map<string, string | null>();
  for (const [slot, value] of Object.entries(rawDisplay)) {
    if (!imageSlots.has(slot)) {
      if (!isDisplayText(value)) return undefined;
      display[slot] = value;
    } else if (value === null || value === '') {
      images.set(slot, null);
    } else if (isFileSource(value)) {
      images.set(slot, value);
    } else {
      return undefined;
    }
  }
  return { values, options, errors, display, images };
}

/** A value a text display slot shows: a string, number, boolean or `null`. */
function isDisplayText(value: unknown): value is DisplayText {
  return (
    value === null ||
    typeof value === 'string' ||
    typeof value === 'number' ||
    typeof value === 'boolean'
  );
}

/** The display-block kinds a page may carry. */
const DISPLAY_BLOCK_KINDS: ReadonlySet<string> = new Set<DisplayBlockKind>([
  'heading',
  'body',
  'image',
]);

/** One optional display-block string field (`text`/`src`/`alt`/`slot`): absent or an
 * explicit `null` → `null`; a string → the string; anything else → `undefined` (malformed). */
function displayStringOf(raw: unknown): string | null | undefined {
  if (raw === undefined || raw === null) return null;
  return typeof raw === 'string' ? raw : undefined;
}

/** One display-only block: a known `kind` plus its optional `text`/`src`/`alt`/`slot`
 * strings. An image block's `src`, when present, is vetted exactly as a media item's — an
 * absolute `https` URL or the same-origin served-media reference — so an off-scheme source
 * taints the frame rather than reaching an `<img>`. `undefined` on anything off-shape. */
function displayBlockOf(raw: unknown): DisplayBlock | undefined {
  if (!isRecord(raw)) return undefined;
  const { kind } = raw;
  if (typeof kind !== 'string' || !DISPLAY_BLOCK_KINDS.has(kind)) return undefined;
  const text = displayStringOf(raw.text);
  if (text === undefined) return undefined;
  const src = displayStringOf(raw.src);
  if (src === undefined) return undefined;
  if (kind === 'image' && src !== null && !isFileSource(src)) return undefined;
  const alt = displayStringOf(raw.alt);
  if (alt === undefined) return undefined;
  const slot = displayStringOf(raw.slot);
  if (slot === undefined) return undefined;
  return { kind: kind as DisplayBlockKind, text, src, alt, slot };
}

/** One page element: a `field` element naming a non-blank property, or a display block.
 * `undefined` on anything off-shape. */
function pageElementOf(raw: unknown): FormPageElement | undefined {
  if (!isRecord(raw)) return undefined;
  if (raw.kind !== 'field') return displayBlockOf(raw);
  const { name } = raw;
  if (typeof name !== 'string' || name.trim() === '') return undefined;
  return { kind: 'field', name };
}

/** A page's elements in drawing order: a list whose every element validates → the parsed
 * list; `undefined` (malformed) on anything off-shape. */
function pageElementsOf(raw: unknown): readonly FormPageElement[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const elements: FormPageElement[] = [];
  for (const one of raw) {
    const element = pageElementOf(one);
    if (element === undefined) return undefined;
    elements.push(element);
  }
  return elements;
}

/** One form page: a non-blank `title`, its elements in drawing order (at least one field
 * for an `input` page; a `review` page carries display blocks only), its `kind` (absent →
 * `input`), and its `button_label` (absent → `null`; a non-blank string else the frame is
 * malformed, like every other wording field). `undefined` on anything off-shape. */
function formPageOf(raw: unknown): FormPage | undefined {
  if (!isRecord(raw)) return undefined;
  const { title } = raw;
  if (typeof title !== 'string' || title.trim() === '') return undefined;
  const elements = pageElementsOf(raw.elements);
  if (elements === undefined) return undefined;
  const rawKind = raw.kind;
  let kind: 'input' | 'review';
  if (rawKind === undefined) kind = 'input';
  else if (rawKind === 'input' || rawKind === 'review') kind = rawKind;
  else return undefined;
  // An input page with no field is a dead step (no controls); a review page carries none.
  if (kind === 'input' && !elements.some((element) => element.kind === 'field')) return undefined;
  const buttonLabel = buttonLabelOf(raw.button_label);
  if (buttonLabel === undefined) return undefined;
  return { title, elements, kind, buttonLabel };
}

/** A page's primary-button label: absent → `null`; a non-blank string → itself;
 * `undefined` (malformed) on a blank or non-string, like every other wording field. */
function buttonLabelOf(raw: unknown): string | null | undefined {
  if (raw === undefined) return null;
  if (typeof raw !== 'string' || raw.trim() === '') return undefined;
  return raw;
}

/** A form's reaction triggers (`reactions` on a form question's frame): absent (`null`),
 * or a record carrying the trigger lists and the `submitted` flag. `undefined` says
 * malformed. */
export function formReactionsOf(raw: unknown): FormReactions | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!isRecord(raw)) return undefined;
  const fieldChanged = reactionFieldsOf(raw.field_changed);
  if (fieldChanged === undefined) return undefined;
  const pageAdvanced = reactionFieldsOf(raw.page_advanced);
  if (pageAdvanced === undefined) return undefined;
  const choices = reactionFieldsOf(raw.choices);
  if (choices === undefined) return undefined;
  const submitted = raw.submitted === undefined ? false : raw.submitted;
  if (typeof submitted !== 'boolean') return undefined;
  return { fieldChanged, pageAdvanced, submitted, choices };
}

/** A reactions trigger list (field/page names): absent → `[]`; a list of non-blank
 * strings → the list; `undefined` (malformed) otherwise. */
function reactionFieldsOf(raw: unknown): readonly string[] | undefined {
  if (raw === undefined) return [];
  if (!Array.isArray(raw)) return undefined;
  const names: string[] = [];
  for (const name of raw) {
    if (typeof name !== 'string' || name.trim() === '') return undefined;
    names.push(name);
  }
  return names;
}

/** A form question's step layout: absent (`null`), or a NON-EMPTY list whose every
 * page validates. `undefined` says malformed. */
export function formPagesOf(raw: unknown): readonly FormPage[] | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const pages: FormPage[] = [];
  for (const one of raw) {
    const page = formPageOf(one);
    if (page === undefined) return undefined;
    pages.push(page);
  }
  return pages;
}

/** The format-dependent extras, validated together by the format that decides
 * whether the wire carries each: `external` carries a string callback ticket and no
 * schema; `form` carries an object schema, no ticket, and optional per-send
 * `data`/`pages`/`reactions`; the scalar formats carry none. Any other spelling — a
 * missing/non-string ticket, a missing/non-object schema, malformed
 * `data`/`pages`/`reactions`, or any of these extras on a format that carries none — is a
 * frame this page will not render: `undefined` says malformed. */
/** The `form` facet: an object schema, no ticket, and optional per-send
 * `data`/`pages`/`reactions`. `undefined` when any of those is off-shape. */
function formFacetOf(
  callbackRaw: unknown,
  schemaRaw: unknown,
  dataRaw: unknown,
  pagesRaw: unknown,
  reactionsRaw: unknown,
): QuestionFacet | undefined {
  if (callbackRaw !== undefined || !isRecord(schemaRaw)) return undefined;
  const formData = formPrefillOf(dataRaw);
  if (formData === undefined) return undefined;
  const pages = formPagesOf(pagesRaw);
  if (pages === undefined) return undefined;
  const reactions = formReactionsOf(reactionsRaw);
  if (reactions === undefined) return undefined;
  return { answerFormat: 'form', callbackUrl: null, schema: schemaRaw, formData, pages, reactions };
}

export function facetOf(
  callbackRaw: unknown,
  schemaRaw: unknown,
  dataRaw: unknown,
  pagesRaw: unknown,
  reactionsRaw: unknown,
  format: AnswerFormat,
): QuestionFacet | undefined {
  const noExtras = dataRaw === undefined && pagesRaw === undefined && reactionsRaw === undefined;
  if (format === 'external') {
    if (typeof callbackRaw !== 'string' || schemaRaw !== undefined || !noExtras) return undefined;
    return {
      answerFormat: format,
      callbackUrl: callbackRaw,
      schema: null,
      formData: null,
      pages: null,
    };
  }
  if (format === 'form') {
    return formFacetOf(callbackRaw, schemaRaw, dataRaw, pagesRaw, reactionsRaw);
  }
  if (callbackRaw !== undefined || schemaRaw !== undefined || !noExtras) return undefined;
  return { answerFormat: format, callbackUrl: null, schema: null, formData: null, pages: null };
}
