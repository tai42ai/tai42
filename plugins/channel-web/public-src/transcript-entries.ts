/**
 * Fold the folded stream and the still-unconfirmed optimistic bubbles into the one
 * ordered list the transcript renders: the stream's own items first, each mapped to
 * its entry kind and carrying the emoji the side it was sent to has put on it, then the
 * pending sends as visitor bubbles wearing their send status (and a Retry id when they
 * failed).
 */
import type { TranscriptEntry } from '@/transcript';
import { type ChatItem, type MessageReactions, NO_REACTIONS } from '@/transcript-model';
import type { OutboxItem } from '@/use-outbox';

/** The emoji an entry shows: the agent's on the visitor's own message, the visitor's on
 * everything the agent sent. */
function reactionsOn(
  item: ChatItem,
  reactions: ReadonlyMap<string, MessageReactions>,
): readonly string[] {
  if (item.kind === 'message' && item.mediumMessageId !== null)
    return (reactions.get(item.mediumMessageId) ?? NO_REACTIONS).out;
  return (reactions.get(item.id) ?? NO_REACTIONS).in;
}

export function buildTranscriptEntries(
  items: readonly ChatItem[],
  reactions: ReadonlyMap<string, MessageReactions>,
  pending: readonly OutboxItem[],
): readonly TranscriptEntry[] {
  const fromStream: TranscriptEntry[] = items.map((item) => {
    if (item.kind === 'unavailable') {
      return { kind: 'unavailable', key: item.id, ts: item.ts };
    }
    const shared = { key: item.id, ts: item.ts, reactions: reactionsOn(item, reactions) };
    if (item.kind === 'message') {
      return {
        ...shared,
        kind: 'message',
        direction: item.direction,
        text: item.text,
        media: item.media,
        status: null,
        error: null,
        retryId: null,
      };
    }
    if (item.kind === 'media') return { ...shared, kind: 'media', item };
    if (item.kind === 'form') return { ...shared, kind: 'form', item };
    return { ...shared, kind: 'question', question: item };
  });
  const unconfirmed: TranscriptEntry[] = pending.map((item) => ({
    kind: 'message',
    key: item.localId,
    direction: 'in',
    text: item.text,
    ts: item.ts,
    media: item.media,
    reactions: [],
    status: item.status,
    error: item.error,
    retryId: item.status === 'failed' ? item.localId : null,
  }));
  return [...fromStream, ...unconfirmed];
}
