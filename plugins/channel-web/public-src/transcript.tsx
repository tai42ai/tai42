/**
 * The scrolling transcript: day dividers, gap-based message grouping, the
 * typing bubble, and tail-following with a "Jump to latest" escape hatch.
 *
 * SCROLL. While the reader is at the tail, new content and every change of height (the
 * region's own or its entries') pull the view down; scrolling up detaches the follow and
 * reveals the jump button, which carries the count of everything that arrived while
 * detached. A send re-attaches it — the visitor's own message is never something they
 * missed. The jump is INSTANT and CONTAINER-ONLY: a reader's move up is told by where the
 * jump left the view, and a window-level scroll drags the composer out of view.
 *
 * GROUPING is pure ({@link buildRows}) — one row per entry plus a divider per new
 * day, with a time stamp on the first entry of each group. A group breaks on a new
 * day, on a gap of {@link GROUP_GAP_MS}, or when the speaker changes.
 */
import { ArrowDownIcon, Button, EmptyState, Spinner } from '@tai42/studio-sdk';
import type { ReactElement } from 'react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { flushSync } from 'react-dom';

import { Bubble, type SendStatus } from '@/bubble';
import { FormCard, type FormCardItem } from '@/form-card';
import { MediaCard, type MediaCardItem, MediaItems, type SendReply } from '@/media-card';
import { OwnReactions, ReceivedReactions, type SendReaction } from '@/message-reactions';
import { QuestionCard, type QuestionItem } from '@/question-card';
import type { MediaItem, SettledEnd } from '@/transcript-model';
import { UnavailableNotice } from '@/unavailable-notice';

/** How close to the bottom edge (px) still counts as "pinned to the tail". */
const BOTTOM_SLACK_PX = 32;

/** A silence this long starts a new message group (and a new time stamp). */
export const GROUP_GAP_MS = 5 * 60_000;

/** Whether the scroll region is at (or within slack of) its bottom edge. */
export function isAtBottom(
  el: Pick<HTMLElement, 'scrollHeight' | 'scrollTop' | 'clientHeight'>,
  slack: number = BOTTOM_SLACK_PX,
): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= slack;
}

/** One thing to render, whether it came off the stream or is still in flight. */
export type TranscriptEntry =
  | {
      readonly kind: 'message';
      readonly key: string;
      readonly direction: 'in' | 'out';
      readonly text: string;
      readonly ts: string;
      /** The visitor's own attachments on this message, rendered above the bubble on
       * their side; `null` when the message carries none. */
      readonly media: readonly MediaItem[] | null;
      /** The emoji the side this message was sent to has put on it. */
      readonly reactions: readonly string[];
      /** Non-null only while the message is the visitor's own and unconfirmed. */
      readonly status: SendStatus | null;
      readonly error: string | null;
      /** The outbox key a retry re-sends, on a failed send only. */
      readonly retryId: string | null;
    }
  | {
      readonly kind: 'question';
      readonly key: string;
      readonly ts: string;
      readonly question: QuestionItem;
      readonly reactions: readonly string[];
    }
  | {
      readonly kind: 'media';
      readonly key: string;
      readonly ts: string;
      readonly item: MediaCardItem;
      readonly reactions: readonly string[];
    }
  | {
      readonly kind: 'form';
      readonly key: string;
      readonly ts: string;
      readonly item: FormCardItem;
      readonly reactions: readonly string[];
    }
  | {
      /** A stored entry the server could not render — a persistent placeholder row,
       * not a bubble. */
      readonly kind: 'unavailable';
      readonly key: string;
      readonly ts: string;
    };

/** An entry that renders as a grouped message row: every kind except the
 * placeholder, which is transparent to grouping and never carries a stamp. */
export type MessageEntry = Exclude<TranscriptEntry, { kind: 'unavailable' }>;

/** A rendered row: a day divider, the unavailable placeholder, or one entry with
 * its grouping decisions. */
export type TranscriptRow =
  | { readonly kind: 'day'; readonly key: string; readonly label: string }
  | { readonly kind: 'unavailable'; readonly key: string }
  | {
      readonly kind: 'entry';
      readonly key: string;
      readonly entry: MessageEntry;
      readonly groupStart: boolean;
      /** The group's time stamp — set on the first entry of a group only. */
      readonly time: string | null;
    };

function startOfDay(at: number): number {
  const date = new Date(at);
  date.setHours(0, 0, 0, 0);
  return date.getTime();
}

/** The next local midnight after `at` — the moment every day divider's label
 * changes. Taken off the calendar rather than by adding 24 hours, so the day a
 * clock change makes 23 or 25 hours long still lands on its own boundary. */
export function startOfNextDay(at: number): number {
  const date = new Date(at);
  date.setHours(24, 0, 0, 0);
  return date.getTime();
}

/** "Today" / "Yesterday" / the written date, in the viewer's own locale. */
export function dayLabel(at: number, now: number): string {
  const days = Math.round((startOfDay(now) - startOfDay(at)) / 86_400_000);
  if (days === 0) return 'Today';
  if (days === 1) return 'Yesterday';
  const sameYear = new Date(at).getFullYear() === new Date(now).getFullYear();
  return new Date(at).toLocaleDateString(undefined, {
    weekday: 'long',
    day: 'numeric',
    month: 'long',
    ...(sameYear ? {} : { year: 'numeric' }),
  });
}

function timeLabel(at: number): string {
  return new Date(at).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
}

/** Who is speaking — a question or a media card is the agent's turn, like an
 * outbound message. The placeholder never groups, so it is not a caller. */
function speakerOf(entry: MessageEntry): 'in' | 'out' {
  return entry.kind === 'message' ? entry.direction : 'out';
}

/**
 * Fold entries into rows. Pure and total: entries are assumed to be in arrival
 * order and to carry parsable timestamps (the stream reducer refuses any frame
 * whose timestamp does not parse), so no row is ever dropped here.
 */
export function buildRows(entries: readonly TranscriptEntry[], now: number): TranscriptRow[] {
  const rows: TranscriptRow[] = [];
  let previousAt: number | null = null;
  let previousSpeaker: 'in' | 'out' | null = null;
  for (const entry of entries) {
    if (entry.kind === 'unavailable') {
      // Transparent to grouping, like a day divider: its own row, no stamp, and
      // the previous-speaker/gap state is left untouched so the next message
      // groups exactly as if the placeholder were not there.
      rows.push({ kind: 'unavailable', key: entry.key });
      continue;
    }
    const at = Date.parse(entry.ts);
    const newDay = previousAt === null || startOfDay(at) !== startOfDay(previousAt);
    if (newDay) rows.push({ kind: 'day', key: `day-${entry.key}`, label: dayLabel(at, now) });
    const speaker = speakerOf(entry);
    const groupStart =
      newDay ||
      speaker !== previousSpeaker ||
      previousAt === null ||
      at - previousAt >= GROUP_GAP_MS;
    rows.push({
      kind: 'entry',
      key: entry.key,
      entry,
      groupStart,
      time: groupStart ? timeLabel(at) : null,
    });
    previousAt = at;
    previousSpeaker = speaker;
  }
  return rows;
}

export interface TranscriptProps {
  /** The chat's name, which a question's form posts its reactions under. */
  readonly identity: string;
  readonly entries: readonly TranscriptEntry[];
  /** How each settled question ended, by interaction id. */
  readonly settled: ReadonlyMap<string, SettledEnd>;
  /** The agent is composing a reply — shown as the animated three-dot bubble. */
  readonly typing: boolean;
  /** The backlog has not arrived yet: show the loader, not an empty conversation. */
  readonly loading: boolean;
  /** No answer can land (an ended session), so every question widget is inert. */
  readonly locked: boolean;
  readonly onAnswer: (interactionId: string, answer: unknown) => Promise<void>;
  readonly onAnswered: () => void;
  readonly onRetry: (retryId: string) => void;
  /** Sends a media card reply chip's text as a regular visitor message — the same
   * send door the composer uses — carrying the tapped option's authored id when set. */
  readonly onSend: SendReply;
  /** Submits one ask-less form card's values through its token door. */
  readonly onSubmitForm: (token: string, values: Record<string, unknown>) => Promise<void>;
  /** Puts one emoji on an entry of the agent's, or takes it off. */
  readonly onReact: SendReaction;
  /** Bumped on every send from this page. The visitor's own message always
   * returns them to the tail and never counts as something they missed. */
  readonly pinToken: number;
}

/**
 * The day the dividers are labelled against. "Today" and "Yesterday" are read off it, so a
 * page left open across midnight would keep yesterday's labels until something else
 * arrived; one timer per day re-dates them on the boundary itself. The state holds the
 * BOUNDARY rather than the wall clock, so a timer that fires a moment early cannot re-arm
 * itself for the same midnight twice.
 */
function useToday(): number {
  const [today, setToday] = useState<number>(() => Date.now());
  useEffect(() => {
    const midnight = startOfNextDay(today);
    const timer = setTimeout(
      () => {
        setToday(midnight);
      },
      Math.max(0, midnight - Date.now()),
    );
    return () => {
      clearTimeout(timer);
    };
  }, [today]);
  return today;
}

export function Transcript({
  identity,
  entries,
  settled,
  typing,
  loading,
  locked,
  onAnswer,
  onAnswered,
  onRetry,
  onSend,
  onSubmitForm,
  onReact,
  pinToken,
}: TranscriptProps): ReactElement {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const entriesRef = useRef<HTMLDivElement | null>(null);
  const [pinned, setPinned] = useState(true);
  const [seen, setSeen] = useState(0);
  const [announce, setAnnounce] = useState(false);
  const today = useToday();
  const rows = useMemo(() => buildRows(entries, today), [entries, today]);

  // Where the last scroll to the tail left the view.
  const tailTopRef = useRef(0);

  const scrollToTail = useCallback(() => {
    const el = scrollRef.current;
    if (el === null) return;
    el.scrollTop = el.scrollHeight;
    tailTopRef.current = el.scrollTop;
  }, []);

  // Reaching the tail arms the follow; moving up from where it left the view detaches it
  // (and reveals the jump affordance). The distance alone does not say the reader left: the
  // event of the follow's own scroll comes a frame late, by when the content may have grown.
  // Detaching is flushed, since a resize observed in this same frame would still pull the
  // reader back.
  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (el === null) return;
    if (isAtBottom(el)) setPinned(true);
    else if (el.scrollTop < tailTopRef.current)
      flushSync(() => {
        setPinned(false);
      });
  }, []);

  // A send re-arms the follow; the tail scroll and the unread count then fall out of it.
  const [lastPinToken, setLastPinToken] = useState(pinToken);
  if (pinToken !== lastPinToken) {
    setLastPinToken(pinToken);
    setPinned(true);
  }
  // At the tail everything that arrived is seen; the count is kept from the moment of leaving it.
  if (pinned && seen !== entries.length) setSeen(entries.length);

  // Follow the tail on new content while pinned. The typing bubble counts as
  // growth — it appears below the last message and would otherwise be cut off.
  // BEFORE paint: a post-paint scroll shows each arriving bubble below the fold
  // for one frame first.
  const growth = entries.length + (typing ? 1 : 0);
  useLayoutEffect(() => {
    if (pinned) scrollToTail();
  }, [growth, entries.length, pinned, scrollToTail]);

  // Follow the tail through a change of height no entry brings: a picture that loads, a
  // keyboard that opens, a window resized. A layout effect, so a reader who scrolls away is
  // let go of in the same commit.
  useLayoutEffect(() => {
    const region = scrollRef.current;
    const list = entriesRef.current;
    if (!pinned || region === null || list === null) return;
    const observer = new ResizeObserver(scrollToTail);
    observer.observe(region);
    observer.observe(list);
    return () => {
      observer.disconnect();
    };
  }, [pinned, scrollToTail]);

  // The live region stays silent until the replayed backlog has settled, so a
  // returning visitor does not have their whole stored conversation read out.
  // Deferred by a macrotask: the settling commit's own rows must be in place
  // before announcements start. A later replay patches entries where they are.
  useEffect(() => {
    if (loading || announce) return;
    const timer = setTimeout(() => {
      setAnnounce(true);
    }, 0);
    return () => {
      clearTimeout(timer);
    };
  }, [loading, announce]);

  const jumpToLatest = useCallback(() => {
    scrollToTail();
    setPinned(true);
  }, [scrollToTail]);

  const unread = Math.max(0, entries.length - seen);

  return (
    <div className="tcw-transcript-frame">
      <div
        ref={scrollRef}
        onScroll={onScroll}
        className={pinned ? 'tcw-transcript tcw-transcript--following' : 'tcw-transcript'}
        data-testid="transcript"
        role="log"
        aria-live={announce ? 'polite' : 'off'}
        aria-relevant="additions"
        aria-label="Conversation"
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- role="log" focusable scroll region for keyboard scroll
        tabIndex={0}
      >
        <div ref={entriesRef} className="tcw-entries" data-testid="transcript-entries">
          {loading ? (
            <div className="tcw-centered">
              <Spinner label="Loading the conversation" />
            </div>
          ) : null}
          {!loading && entries.length === 0 && !typing ? (
            <div className="tcw-centered">
              <EmptyState
                title="Start the conversation"
                description="Send a message and the reply lands right here."
              />
            </div>
          ) : null}
          {rows.map((row) =>
            row.kind === 'day' ? (
              <p key={row.key} className="tcw-day">
                <span>{row.label}</span>
              </p>
            ) : row.kind === 'unavailable' ? (
              <UnavailableNotice key={row.key} />
            ) : (
              <EntryRow
                key={row.key}
                identity={identity}
                row={row}
                settled={settled}
                locked={locked}
                onAnswer={onAnswer}
                onAnswered={onAnswered}
                onRetry={onRetry}
                onSend={onSend}
                onSubmitForm={onSubmitForm}
                onReact={onReact}
              />
            ),
          )}
          {typing ? <TypingBubble /> : null}
        </div>
      </div>
      {!pinned ? (
        <div className="tcw-jump-wrap">
          <Button
            type="button"
            variant="secondary"
            className="tcw-jump"
            onClick={jumpToLatest}
            data-testid="jump-to-latest"
          >
            <ArrowDownIcon aria-hidden="true" />
            {unread > 0 ? `${String(unread)} new` : 'Jump to latest'}
          </Button>
        </div>
      ) : null}
    </div>
  );
}

interface EntryRowProps extends Omit<
  TranscriptProps,
  'entries' | 'typing' | 'loading' | 'pinToken'
> {
  readonly row: Extract<TranscriptRow, { kind: 'entry' }>;
}

function EntryRow({
  identity,
  row,
  settled,
  locked,
  onAnswer,
  onAnswered,
  onRetry,
  onSend,
  onSubmitForm,
  onReact,
}: EntryRowProps): ReactElement {
  const { entry, time } = row;
  return (
    <div className="tcw-group">
      {time !== null ? (
        <p
          className={
            entry.kind === 'message' && entry.direction === 'in'
              ? 'tcw-time tcw-time--in'
              : 'tcw-time'
          }
        >
          {time}
        </p>
      ) : null}
      {entry.kind === 'question' ? (
        <QuestionCard
          identity={identity}
          question={entry.question}
          settled={settled.get(entry.question.interactionId) ?? null}
          onAnswer={onAnswer}
          onAnswered={onAnswered}
          locked={locked}
        />
      ) : entry.kind === 'media' ? (
        <MediaCard item={entry.item} onSend={onSend} locked={locked} />
      ) : entry.kind === 'form' ? (
        <FormCard item={entry.item} onSubmitForm={onSubmitForm} locked={locked} />
      ) : (
        <MessageRow message={entry} groupStart={row.groupStart} onRetry={onRetry} />
      )}
      {speakerOf(entry) === 'in' ? (
        <ReceivedReactions emojis={entry.reactions} />
      ) : (
        <OwnReactions
          messageId={entry.key}
          emojis={entry.reactions}
          locked={locked}
          onReact={onReact}
        />
      )}
    </div>
  );
}

/** One message entry: its attachments above, then its bubble wearing any send status
 * and, on a failed send, its Retry. */
function MessageRow({
  message,
  groupStart,
  onRetry,
}: {
  readonly message: Extract<TranscriptEntry, { kind: 'message' }>;
  readonly groupStart: boolean;
  readonly onRetry: (retryId: string) => void;
}): ReactElement {
  const { retryId } = message;
  return (
    <>
      {message.media !== null ? (
        <div
          className={`tcw-row tcw-row--${message.direction} tcw-media-${message.direction} ${
            groupStart ? 'tcw-row--start' : 'tcw-row--continued'
          }`}
        >
          <MediaItems media={message.media} />
        </div>
      ) : null}
      {message.text !== '' || message.status !== null || message.media === null ? (
        <Bubble
          direction={message.direction}
          text={message.text}
          status={message.status}
          error={message.error}
          groupStart={message.media === null && groupStart}
          {...(retryId !== null
            ? {
                onRetry: () => {
                  onRetry(retryId);
                },
              }
            : {})}
        />
      ) : null}
    </>
  );
}

/** The animated three-dot bubble. The dots are spans painted by the stylesheet,
 * which stands the animation down under `prefers-reduced-motion`. */
function TypingBubble(): ReactElement {
  return (
    <div className="tcw-row tcw-row--out tcw-row--start" data-testid="typing">
      <div className="tcw-bubble tcw-bubble--typing">
        <span className="tcw-dots" role="status" aria-label="Typing a reply">
          <span className="tcw-dot" />
          <span className="tcw-dot" />
          <span className="tcw-dot" />
        </span>
      </div>
    </div>
  );
}
