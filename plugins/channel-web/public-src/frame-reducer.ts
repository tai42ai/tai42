/**
 * Fold one transcript frame into the model. Pure — the same model and frame always
 * give the same outcome — so the whole transcript behaviour is testable without a
 * stream. A malformed frame is SURFACED as an outcome, never rendered as a blank
 * bubble and never dropped in silence.
 *
 * Entries are at-least-once (a reconnect replays the whole backlog), so items are
 * de-duplicated by entry id and a redelivered entry replaces its twin in place
 * rather than appending a second bubble.
 */
import {
  cardOptionsOf,
  clientMessageIdOf,
  facetOf,
  footerOf,
  formPagesOf,
  formPrefillOf,
  headerOf,
  isTimestamp,
  locationOf,
  mediaOf,
  messageIdOf,
  messageReactionOf,
  optionsOf,
  parseJson,
  sectionsOf,
} from '@/frame-parse';
import { isRecord } from '@/guards';
import type { SseFrame } from '@/sse';
import {
  ANSWER_FORMATS,
  type AnswerFormat,
  type CardOption,
  type ChatItem,
  type LocationPoint,
  type MediaItem,
  type MessageReaction,
  NO_REACTIONS,
  type OptionSection,
  type SettledEnd,
  type StreamModel,
} from '@/transcript-model';
import { wordingOf } from '@/wording-parse';

/** One `chat.working` frame: the agent is working on a reply (`active`) or has
 * stopped, and how long the page shows an active frame no later one replaces. */
export interface WorkingFrame {
  readonly id: string;
  readonly active: boolean;
  readonly ttlSeconds: number;
}

/** What one frame did: advanced the model, completed the backlog, carried the
 * agent's working state (never a transcript item), or arrived malformed (which the
 * caller surfaces — it is never swallowed). */
export type FrameOutcome =
  | { readonly kind: 'model'; readonly model: StreamModel }
  | { readonly kind: 'backlog-done' }
  | { readonly kind: 'working'; readonly working: WorkingFrame }
  | { readonly kind: 'malformed'; readonly event: string };

function malformed(event: string): FrameOutcome {
  return { kind: 'malformed', event };
}

/** Add or replace one item, keeping arrival order. A redelivered entry (the
 * backlog replay after a reconnect) patches its twin instead of appending. */
function withItem(model: StreamModel, item: ChatItem): StreamModel {
  if (!model.ids.has(item.id)) {
    return {
      ...model,
      items: [...model.items, item],
      ids: new Set(model.ids).add(item.id),
    };
  }
  return {
    ...model,
    items: model.items.map((existing) => (existing.id === item.id ? item : existing)),
  };
}

function applyMessageFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  id: string,
  event: string,
): FrameOutcome {
  const { direction, text, ts } = payload;
  if (direction !== 'in' && direction !== 'out') return malformed(event);
  if (typeof text !== 'string' || !isTimestamp(ts)) return malformed(event);
  const clientMessageId = clientMessageIdOf(payload.client_message_id);
  if (clientMessageId === undefined) return malformed(event);
  const mediumMessageId = direction === 'in' ? messageIdOf(payload.medium_message_id) : null;
  if (mediumMessageId === undefined) return malformed(event);
  // The visitor's own attachments ride the inbound message; parsed by the same
  // vetted-media check a card's media is, so one off-shape item taints the frame
  // rather than reaching an `src`/`href` unchecked.
  const parsedMedia = mediaOf(payload.media);
  if (parsedMedia === undefined) return malformed(event);
  // A message's media is absent or non-empty: an empty list carries no attachment,
  // so it folds to null and the message renders text-only rather than an empty
  // media row above no bubble.
  const media = parsedMedia?.length === 0 ? null : parsedMedia;
  return {
    kind: 'model',
    model: withItem(model, {
      kind: 'message',
      id,
      direction,
      mediumMessageId,
      text,
      ts,
      media,
      clientMessageId,
    }),
  };
}

/** The media card's cross-field contract, mirroring the wire's own rules so a frame
 * off them never renders: one choice surface (options XOR sections); a header/footer
 * rides an interactive card (it needs options or sections); a card with no content
 * at all is a plain notify the wire sends as `chat.message`. */
function mediaCardIsCoherent(
  media: readonly MediaItem[] | null,
  options: readonly CardOption[] | null,
  sections: readonly OptionSection[] | null,
  header: MediaItem | null,
  footer: string | null,
  location: LocationPoint | null,
): boolean {
  if (options !== null && sections !== null) return false;
  const hasChoice = options !== null || sections !== null;
  if ((header !== null || footer !== null) && !hasChoice) return false;
  if (media === null && !hasChoice && location === null) return false;
  return true;
}

function applyMediaFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  id: string,
  event: string,
): FrameOutcome {
  const { direction, text, ts } = payload;
  // The card is always the agent's turn; the wire fixes its direction to `out`.
  if (direction !== 'out') return malformed(event);
  if (typeof text !== 'string' || !isTimestamp(ts)) return malformed(event);
  const media = mediaOf(payload.media);
  if (media === undefined) return malformed(event);
  const options = cardOptionsOf(payload.options);
  if (options === undefined) return malformed(event);
  const sections = sectionsOf(payload.sections);
  if (sections === undefined) return malformed(event);
  const header = headerOf(payload.header);
  if (header === undefined) return malformed(event);
  const footer = footerOf(payload.footer);
  if (footer === undefined) return malformed(event);
  const location = locationOf(payload.location);
  if (location === undefined) return malformed(event);
  const wording = wordingOf(payload.wording);
  if (wording === undefined) return malformed(event);
  if (!mediaCardIsCoherent(media, options, sections, header, footer, location)) {
    return malformed(event);
  }
  return {
    kind: 'model',
    model: withItem(model, {
      kind: 'media',
      id,
      text,
      media,
      options,
      sections,
      header,
      footer,
      location,
      wording,
      ts,
    }),
  };
}

function applyFormFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  id: string,
  event: string,
): FrameOutcome {
  const { text, schema, token, ts } = payload;
  if (typeof text !== 'string' || !isTimestamp(ts)) return malformed(event);
  // Strict: the schema must be an object and the token a non-blank string —
  // without either the card has no widget to render or no door to submit to,
  // and a silently dropped control is exactly what "malformed" exists to stop.
  if (!isRecord(schema)) return malformed(event);
  if (typeof token !== 'string' || token.trim() === '') return malformed(event);
  const media = mediaOf(payload.media);
  if (media === undefined) return malformed(event);
  const location = locationOf(payload.location);
  if (location === undefined) return malformed(event);
  // The per-send enrichment the card opens filled in from — parsed exactly as a
  // `form` question's, so a malformed `data`/`pages` taints the frame rather than
  // rendering a blank or half-built form.
  const formData = formPrefillOf(payload.data);
  if (formData === undefined) return malformed(event);
  const pages = formPagesOf(payload.pages);
  if (pages === undefined) return malformed(event);
  const wording = wordingOf(payload.wording);
  if (wording === undefined) return malformed(event);
  return {
    kind: 'model',
    model: withItem(model, {
      kind: 'form',
      id,
      text,
      schema,
      token,
      media,
      location,
      formData,
      pages,
      wording,
      ts,
    }),
  };
}

function applyQuestionFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  id: string,
  event: string,
): FrameOutcome {
  const { interaction_id, question, answer_format, callback_url, schema, timeout_at, ts } = payload;
  const options = optionsOf(payload.options);
  if (typeof interaction_id !== 'string') return malformed(event);
  if (typeof question !== 'string') return malformed(event);
  if (typeof answer_format !== 'string' || !ANSWER_FORMATS.has(answer_format)) {
    return malformed(event);
  }
  const facet = facetOf(
    callback_url,
    schema,
    payload.data,
    payload.pages,
    payload.reactions,
    answer_format as AnswerFormat,
  );
  if (facet === undefined) return malformed(event);
  if (!isTimestamp(timeout_at) || !isTimestamp(ts)) return malformed(event);
  if (options === undefined) return malformed(event);
  // The same vetted-media parse the media card uses — one off-shape item taints
  // the whole frame, so an image `src`/link `href` on the question is as trusted
  // as one on a card.
  const media = mediaOf(payload.media);
  if (media === undefined) return malformed(event);
  const wording = wordingOf(payload.wording);
  if (wording === undefined) return malformed(event);
  return {
    kind: 'model',
    model: withItem(model, {
      kind: 'question',
      id,
      interactionId: interaction_id,
      question,
      options,
      media,
      timeoutAt: timeout_at,
      wording,
      ts,
      ...facet,
    }),
  };
}

function applyUnavailableFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  id: string,
  event: string,
): FrameOutcome {
  // The server emits this in place of a stored entry it could not render, so the
  // only fields it carries are the entry id (already checked) and its ordering
  // timestamp; an unparsable ts taints the frame like every other entry's.
  if (!isTimestamp(payload.ts)) return malformed(event);
  return {
    kind: 'model',
    model: withItem(model, { kind: 'unavailable', id, ts: payload.ts }),
  };
}

const SETTLED_ENDS: ReadonlySet<string> = new Set<SettledEnd>(['answered', 'withdrawn']);

function isSettledEnd(value: unknown): value is SettledEnd {
  return typeof value === 'string' && SETTLED_ENDS.has(value);
}

/** Record how a question ended. Recorded by interaction id rather than applied to
 * the question item, so an end that arrives BEFORE its question (or without one)
 * still settles the widget when the question shows up; a question keeps the
 * first end it was given. */
function withSettled(model: StreamModel, interactionId: string, end: SettledEnd): FrameOutcome {
  if (model.settled.has(interactionId)) return { kind: 'model', model };
  return {
    kind: 'model',
    model: { ...model, settled: new Map(model.settled).set(interactionId, end) },
  };
}

function applyAnsweredFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  event: string,
): FrameOutcome {
  const interactionId = payload.interaction_id;
  if (typeof interactionId !== 'string') return malformed(event);
  return withSettled(model, interactionId, 'answered');
}

function applySettledFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  event: string,
): FrameOutcome {
  const { interaction_id: interactionId, end } = payload;
  if (typeof interactionId !== 'string' || !isSettledEnd(end)) return malformed(event);
  return withSettled(model, interactionId, end);
}

/** Put one emoji on a message, or take it off. Recorded by the message's id rather than
 * applied to its item, so a reaction that arrives before its message shows with it. */
function withReaction(
  model: StreamModel,
  { messageId, direction, emoji, removed }: MessageReaction,
): StreamModel {
  const held = model.reactions.get(messageId) ?? NO_REACTIONS;
  const side = held[direction];
  if (side.includes(emoji) !== removed) return model;
  const next = removed ? side.filter((one) => one !== emoji) : [...side, emoji];
  return {
    ...model,
    reactions: new Map(model.reactions).set(messageId, { ...held, [direction]: next }),
  };
}

/** A redelivered reaction changes nothing: folded again, an emoji since taken off would
 * come back until the replay reached its removal. */
function applyMessageReactionFrame(
  model: StreamModel,
  payload: Record<string, unknown>,
  id: string,
  event: string,
): FrameOutcome {
  const reaction = messageReactionOf(payload);
  if (reaction === undefined || !isTimestamp(payload.ts)) return malformed(event);
  if (model.ids.has(id)) return { kind: 'model', model };
  const seen = { ...model, ids: new Set(model.ids).add(id) };
  return { kind: 'model', model: withReaction(seen, reaction) };
}

function applyWorkingFrame(
  payload: Record<string, unknown>,
  id: string,
  event: string,
): FrameOutcome {
  const { active, ttl } = payload;
  if (typeof active !== 'boolean') return malformed(event);
  if (typeof ttl !== 'number' || !Number.isFinite(ttl) || ttl <= 0) return malformed(event);
  return { kind: 'working', working: { id, active, ttlSeconds: ttl } };
}

/**
 * Fold one frame into the model. Pure — the same model and frame always give the
 * same outcome — so the whole transcript behaviour is testable without a stream.
 */
export function applyFrame(model: StreamModel, frame: SseFrame): FrameOutcome {
  if (frame.event === 'chat.backlog_done') return { kind: 'backlog-done' };

  const payload = parseJson(frame.data);
  if (payload === null) return malformed(frame.event);
  const id = payload.id;
  if (typeof id !== 'string') return malformed(frame.event);

  switch (frame.event) {
    case 'chat.message':
      return applyMessageFrame(model, payload, id, frame.event);
    case 'chat.media':
      return applyMediaFrame(model, payload, id, frame.event);
    case 'chat.form':
      return applyFormFrame(model, payload, id, frame.event);
    case 'chat.question':
      return applyQuestionFrame(model, payload, id, frame.event);
    case 'chat.answered':
      return applyAnsweredFrame(model, payload, frame.event);
    case 'chat.settled':
      return applySettledFrame(model, payload, frame.event);
    case 'chat.message_reaction':
      return applyMessageReactionFrame(model, payload, id, frame.event);
    case 'chat.unavailable':
      return applyUnavailableFrame(model, payload, id, frame.event);
    case 'chat.working':
      return applyWorkingFrame(payload, id, frame.event);
    default:
      return malformed(frame.event);
  }
}
