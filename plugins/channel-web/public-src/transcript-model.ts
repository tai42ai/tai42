/**
 * The transcript data model: the typed shapes one visitor's conversation folds
 * into, and the empty model a fresh subscription starts from.
 *
 * A frame that is a transcript ENTRY becomes an item, in arrival order. A frame about
 * an entry — a question's end, a message's reaction — is no item: it is recorded under
 * the id it names, so it holds whether that entry came before it or comes after it.
 */
import type { JsonSchema } from '@tai42/studio-sdk';

/** The permissive schema type the form widget renders, re-exported so a question
 * consumer types against one import. */
export type { JsonSchema };

/** The answer shapes a channel-delivered question can take. `form` IS delivered to
 * this channel — the page advertises `supports_form_delivery` and renders a
 * schema-driven form widget for it. A `free` question is shown and answered as a
 * `text` one: its reply is sent as typed, and the platform reads it. */
export type AnswerFormat = 'text' | 'free' | 'confirm' | 'select' | 'form' | 'external';

export const ANSWER_FORMATS: ReadonlySet<string> = new Set<AnswerFormat>([
  'text',
  'free',
  'confirm',
  'select',
  'form',
  'external',
]);

/** One per-send choice for a form field: `value` is submitted as the answer,
 * `label` is shown in its place (`null` shows the value itself), and `description`
 * is an optional second line the widget folds onto the option text after an em dash
 * (`null`/absent shows none). A
 * per-send option list REPLACES a property's schema choices for this one delivery. */
export interface FormOptionData {
  readonly value: string;
  readonly label: string | null;
  readonly description?: string | null;
}

/** A form question's per-send enrichment: `values` prefills top-level properties
 * (shown filled in) and `options` supplies the per-send choice list for a property,
 * keyed by property name. Both keyed by the schema's top-level property names. */
export interface FormPrefill {
  readonly values: Readonly<Record<string, unknown>>;
  readonly options: Readonly<Record<string, readonly FormOptionData[]>>;
}

/** The kind of a display-only block a form page may carry among its input fields: a
 * `heading` or `body` text block, or an `image`. */
export type DisplayBlockKind = 'heading' | 'body' | 'image';

/** One display-only block on a form page (never an input): `text` carries a
 * heading/body's words; `src`/`alt` carry an image's source and alt text; an optional
 * `slot` names a slot whose current value the block shows in place of static `text`
 * (filled by a reaction's `display` update — a computed total among them). Each optional field is `null` when the wire omitted it. */
export interface DisplayBlock {
  readonly kind: DisplayBlockKind;
  readonly text: string | null;
  readonly src: string | null;
  readonly alt: string | null;
  readonly slot: string | null;
}

/** One input field on a form page: `name` is the top-level property it shows. */
export interface FieldElement {
  readonly kind: 'field';
  readonly name: string;
}

/** One element of a form page, in drawing order: an input field or a display block. */
export type FormPageElement = FieldElement | DisplayBlock;

/** One step of a stepped form: `title` heads the step and `elements` are what it draws,
 * in order — its input fields and display blocks among them. Across a form's pages every
 * property appears as a field exactly once; absent pages means one page. `kind` marks a
 * terminal `review` step — its display blocks, a generic readback of entered values and
 * the confirm footer, carrying no field — or an ordinary `input` step. `buttonLabel` is the text of the step's
 * primary button — the one that advances from an input step or submits from the last —
 * in the sender's words; `null` when the step sets none, so the step shows the generic
 * word. */
export interface FormPage {
  readonly title: string;
  readonly elements: readonly FormPageElement[];
  readonly kind: 'input' | 'review';
  readonly buttonLabel: string | null;
}

/** When a form reacts while it is open: the plain, renderer-readable description of
 * WHEN the form rounds-trips to its reaction door. `fieldChanged` names the fields whose
 * change fires a reaction; `pageAdvanced` names the pages (by title) whose advance fires
 * one; `submitted` is true when the submission is checked by a reaction before it is
 * accepted; `choices` names the fields whose choice list a reaction may replace while the
 * form is open. `null` on a static (non-reacting) form. */
export interface FormReactions {
  readonly fieldChanged: readonly string[];
  readonly pageAdvanced: readonly string[];
  readonly submitted: boolean;
  readonly choices: readonly string[];
}

/** A text display slot's value: shown as its text (a computed total is a number); `null`
 * leaves the slot unfilled, so the block shows its own text. */
export type DisplayText = string | number | boolean | null;

/** The form update a reaction door returns: `values` sets field values (a `null` clears
 * the field); `options`
 * replaces the per-send choice list of option-bearing fields; `errors` shows per-field
 * messages (keyed by field name); `display` fills text display slots (keyed by slot name) —
 * a computed total among them; `images` fills image slots. Each is empty when the reaction
 * supplied none. */
export interface FormUpdate {
  readonly values: Readonly<Record<string, unknown>>;
  readonly options: Readonly<Record<string, readonly FormOptionData[]>>;
  readonly errors: Readonly<Record<string, string>>;
  readonly display: Readonly<Record<string, DisplayText>>;
  /** A reaction's vetted source per image slot; null clears the picture. */
  readonly images: ReadonlyMap<string, string | null>;
}

/** Which of the three declared events a reaction round-trip reports. */
export type ReactionEventKind = 'field_changed' | 'page_advanced' | 'submitted';

/** The event a reaction round-trip reports to the door: `kind` is which event fired,
 * `field` names the changed field for a `field_changed`, `page` names the advanced-from
 * page (by title) for a `page_advanced`; a `submitted` carries neither. */
export interface ReactionEvent {
  readonly kind: ReactionEventKind;
  readonly field?: string;
  readonly page?: string;
}

/** The format-dependent extras a question row carries, keyed by the format that
 * decides whether the wire carries each: the interactions callback ticket for
 * `external` (the one widget that opens it), the JSON answer schema for `form` (the
 * one widget that builds an answer from it) plus that form's optional per-send
 * `formData` and `pages`, and none of these for the scalar formats. Extras and format
 * travel as ONE type, so a widget that reads an extra has the format that guarantees
 * it. */
export type QuestionFacet =
  | {
      readonly answerFormat: 'external';
      readonly callbackUrl: string;
      readonly schema: null;
      readonly formData: null;
      readonly pages: null;
    }
  | {
      readonly answerFormat: 'form';
      readonly callbackUrl: null;
      readonly schema: JsonSchema;
      /** Per-send prefill + choices, or `null` when the ask carried none. */
      readonly formData: FormPrefill | null;
      /** The form's steps, or `null` for one page. */
      readonly pages: readonly FormPage[] | null;
      /** The form's reaction triggers when it reacts while open, or `null` for a
       * static form. The widget reads these to know which on-change / page-advance /
       * submit events to round-trip to the reaction door. */
      readonly reactions: FormReactions | null;
    }
  | {
      readonly answerFormat: 'text' | 'free' | 'confirm' | 'select';
      readonly callbackUrl: null;
      readonly schema: null;
      readonly formData: null;
      readonly pages: null;
    };

/** The media kinds the page renders: an inline `image`, a `document` download
 * card, native `video`/`audio` players, and a safe outbound `link` anchor. */
export type MediaKind = 'image' | 'link' | 'document' | 'video' | 'audio';

/** One attachment on a card or a question. The url is already proven absolute by
 * the reducer — `https:` for a file kind (image/document/video/audio), `http(s):`
 * for a link — so a renderer sets it as an attribute without re-checking.
 * `filename` is the document's suggested download name and is `null` on every
 * other kind (the server sends it on a document only). */
export interface MediaItem {
  readonly kind: MediaKind;
  readonly url: string;
  readonly caption: string | null;
  readonly filename: string | null;
}

/** A tappable reply option: a tap SUBMITS `text` as the visitor's next message.
 * `description` is an optional secondary line; `id` is the author-set stable id
 * that rides the submission (`params.reply_id`) when set. */
export interface ReplyOption {
  readonly kind: 'reply';
  readonly text: string;
  readonly description: string | null;
  readonly id: string | null;
}

/** A tappable link action: a tap OPENS `url` (a new tab), submitting nothing.
 * The url is proven absolute `http(s):` by the reducer. Distinct from a reply. */
export interface LinkOption {
  readonly kind: 'link';
  readonly label: string;
  readonly url: string;
}

/** One tappable option on a card: a reply chip or a link action. */
export type CardOption = ReplyOption | LinkOption;

/** One titled section of a sectioned option list: a header and its non-empty
 * reply rows (a section holds reply rows only — a link is a button, never a row). */
export interface OptionSection {
  readonly title: string;
  readonly rows: readonly ReplyOption[];
}

/** A shared geographic point rendered as a map-pin element. The coordinates are
 * finite and in WGS84 range; `name`/`address` are optional labels. */
export interface LocationPoint {
  readonly latitude: number;
  readonly longitude: number;
  readonly name: string | null;
  readonly address: string | null;
}

/** The caller's words for one form field, keyed by property name in {@link FormWording.fields}:
 * its picker placeholder (its empty-state prompt), its sentence for a value that breaks the
 * field's declared shape, its sentence for a missing required value, the review readback of
 * a yes/no value (`trueLabel`/`falseLabel`), and a list field's add and remove buttons, item
 * heading and empty-list line. Each `null` when the caller set none. */
export interface FieldWording {
  readonly choiceLabel: string | null;
  readonly invalid: string | null;
  readonly trueLabel: string | null;
  readonly falseLabel: string | null;
  readonly required: string | null;
  readonly addItem: string | null;
  readonly removeItem: string | null;
  readonly itemLabel: string | null;
  readonly noItems: string | null;
}

/** The caller's words for a form's chrome: the terminal button of a one-page form
 * (`submit`), the Back button of a stepped form (`back`), the
 * stepped form's progress line (`stepProgress`, with `{step}` and `{steps}`), and the
 * per-field words (`fields`). The web form draws no form `title`/`open`/`cancel`/
 * `review_empty` (it is rendered inline), so those catalogue members are not read here.
 * Each word is `null` when the caller set none. */
export interface FormWording {
  readonly submit: string | null;
  readonly back: string | null;
  readonly stepProgress: string | null;
  readonly fields: Readonly<Record<string, FieldWording>>;
}

/** The caller's words for a choice list. The web draws the accessible name of a flat
 * group of option buttons (`groupLabel`); `null` when the caller set none. */
export interface ChoiceWording {
  readonly groupLabel: string | null;
}

/** The caller's words for a question's answer controls: the
 * link-out control (`open`), the affirmative/negative controls (`confirm`/`decline`), the
 * send button (`submit`) and the empty-input hint (`replyHint`). Each is `null` when the
 * caller set none. */
export interface AnswerWording {
  readonly open: string | null;
  readonly confirm: string | null;
  readonly decline: string | null;
  readonly submit: string | null;
  readonly replyHint: string | null;
}

/** The caller's words for a live question card's countdown: the visible plural line
 * (`secondsLeft`, carrying a `{seconds}` token), the visible singular (`oneSecondLeft`),
 * and the three spoken lines at the minute/half-minute/ten-second thresholds. Each is
 * `null` when the caller set none. */
export interface CountdownWording {
  readonly secondsLeft: string | null;
  readonly oneSecondLeft: string | null;
  readonly underMinute: string | null;
  readonly underHalfMinute: string | null;
  readonly underTenSeconds: string | null;
}

/** The caller's words for in-flight and settled status copy: the in-flight send label
 * (`sending`), the settled-card badges (`answered`/`expired`/`closed`), the ask-less
 * form's local sent badge (`sent`), and the live-countdown words (`countdown`). Each is `null` when the caller set none. */
export interface StatusWording {
  readonly sending: string | null;
  readonly answered: string | null;
  readonly expired: string | null;
  readonly closed: string | null;
  readonly sent: string | null;
  readonly countdown: CountdownWording | null;
}

/** The send's catalogue of platform-drawn texts, parsed down to the chapters the web
 * surface draws (`form`, `choice`, `answer`, `status`). A chapter is `null` when the
 * caller set none of its members. The catalogue's message-line (`lines`) and
 * answer-page (`answer_page`) chapters are valid for a send but draw nothing on the
 * web surface, so they are accepted off the wire and not carried here. */
export interface Wording {
  readonly form: FormWording | null;
  readonly choice: ChoiceWording | null;
  readonly answer: AnswerWording | null;
  readonly status: StatusWording | null;
}

/** Everything a question row carries apart from its ticket. */
interface QuestionBase {
  readonly kind: 'question';
  readonly id: string;
  readonly interactionId: string;
  readonly question: string;
  readonly options: readonly string[] | null;
  /** Display media shown WITH the question — the same shape a media card carries.
   * `null` when the question carries none. Display-only: never part of the answer. */
  readonly media: readonly MediaItem[] | null;
  readonly timeoutAt: string;
  readonly ts: string;
  /** The send's platform-drawn texts the question's surfaces draw — the answer
   * controls, field placeholders, settled-state badges and countdown.
   * `null` when the send carried none; each surface then shows its own word. */
  readonly wording: Wording | null;
}

/** One rendered row of the transcript. */
export type ChatItem =
  | {
      /** An agent-sent ask-less form card: a prompt, a fillable schema and the
       * server-minted token its submission door is named by. Always the agent's
       * turn. Unlike a question it has no deadline, no answered state and no
       * options — it stays fillable for as long as it replays. */
      readonly kind: 'form';
      readonly id: string;
      readonly text: string;
      readonly schema: JsonSchema;
      readonly token: string;
      readonly media: readonly MediaItem[] | null;
      /** A shared location the form rides alongside its fields — a map-pin
       * element. `null` when the form carries none. */
      readonly location: LocationPoint | null;
      /** Per-send prefill + choices, or `null` when the card carried none — the
       * same enrichment a `form` question rides, so an ask-less form opens filled in. */
      readonly formData: FormPrefill | null;
      /** The form's steps, or `null` for one page. */
      readonly pages: readonly FormPage[] | null;
      /** The send's platform-drawn texts the card's surfaces draw — the terminal
       * button, field placeholders and status copy. `null` when the send carried
       * none; each surface then shows its own word. */
      readonly wording: Wording | null;
      readonly ts: string;
    }
  | {
      readonly kind: 'message';
      readonly id: string;
      /** `in` is the visitor's own message, `out` the agent's. */
      readonly direction: 'in' | 'out';
      /** The id a reaction names the visitor's own message by; `null` on the agent's,
       * which is named by its `id`. */
      readonly mediumMessageId: string | null;
      readonly text: string;
      readonly ts: string;
      /** The attachments the visitor sent with this message — the same shape a media
       * card carries, so the visitor's own upload renders through the media
       * components. Rides an inbound message only; `null` when the message carries
       * none. */
      readonly media: readonly MediaItem[] | null;
      /** The idempotency key the sender put on this message, echoed back onto their
       * own frame. It is what identifies a message as one THIS page sent even when
       * the door's answer never arrived, so the optimistic bubble can be retired
       * without the id that answer would have carried. `null` on anything sent
       * without a key — the agent's own messages included. */
      readonly clientMessageId: string | null;
    }
  | {
      /** An agent-sent rich card: markdown text with any media (image/document/
       * video/audio/link), a flat option list (reply chips + link actions) OR a
       * sectioned reply list, an optional media header and muted footer, and an
       * optional location map-pin. Always the agent's turn, so it carries no
       * direction. `options` and `sections` are mutually exclusive. */
      readonly kind: 'media';
      readonly id: string;
      readonly text: string;
      readonly media: readonly MediaItem[] | null;
      readonly options: readonly CardOption[] | null;
      readonly sections: readonly OptionSection[] | null;
      readonly header: MediaItem | null;
      readonly footer: string | null;
      readonly location: LocationPoint | null;
      /** The send's platform-drawn texts the card draws — the accessible name of the
       * flat reply-option group. `null` when the send carried none; the group then
       * shows its own word. */
      readonly wording: Wording | null;
      readonly ts: string;
    }
  | (QuestionBase & QuestionFacet)
  | {
      /** A stored entry the server could not render, replayed as a dedicated
       * placeholder so the visitor sees a persistent marker where the message was
       * rather than a silent gap. Ordered by its own `ts` like every other entry. */
      readonly kind: 'unavailable';
      readonly id: string;
      readonly ts: string;
    };

/** How a question ended, as a `chat.answered` or `chat.settled` frame reports it. */
export type SettledEnd = 'answered' | 'withdrawn';

/** One `chat.message_reaction` frame: an emoji put on a message, or taken off it, by the
 * visitor (`in`) or by the other side (`out`). */
export interface MessageReaction {
  readonly messageId: string;
  readonly direction: 'in' | 'out';
  readonly emoji: string;
  readonly removed: boolean;
}

/** The emoji each side has on one message, in the order they were put. */
export type MessageReactions = Readonly<Record<MessageReaction['direction'], readonly string[]>>;

export const NO_REACTIONS: MessageReactions = { in: [], out: [] };

/** The folded stream: the ordered items, a fast index of the ids folded for the dedupe,
 * how each settled question ended, by interaction id, and the emoji on each message, by
 * the id a reaction names it by. */
export interface StreamModel {
  readonly items: readonly ChatItem[];
  readonly ids: ReadonlySet<string>;
  readonly settled: ReadonlyMap<string, SettledEnd>;
  readonly reactions: ReadonlyMap<string, MessageReactions>;
}

export const EMPTY_MODEL: StreamModel = {
  items: [],
  ids: new Set(),
  settled: new Map(),
  reactions: new Map(),
};
