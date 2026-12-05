/**
 * The inline card for one `ask` question: the prompt, any display media, the
 * per-format answer controls, a live countdown, and the settled-state badge.
 *
 * A question is LIVE only while it is neither settled nor past its deadline.
 * Settled is authoritative from the transcript (`chat.answered`, `chat.settled`),
 * so a question answered from another tab, or ended anywhere else, settles here too. The deadline is watched by a
 * SELF-RESCHEDULING timer that sleeps until the last minute and only then ticks
 * per second — a question hours out costs one timer, not one render a second. The
 * per-second text is for the eye alone; what is SPOKEN changes only at coarse
 * thresholds, so a minute of ticks cannot drown out the transcript's live region.
 *
 * Every settled state wears a badge, and a card that takes the controls away under
 * the visitor — by settling, or by sending the answer they just gave — keeps focus
 * on itself rather than dropping it to the document.
 */
import { Badge } from '@tai42/studio-sdk';
import type { ReactElement, RefObject } from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';

import { ANSWER_REFUSED_CODE, ANSWER_RETRIES_SPENT_CODE, ChatApiError } from '@/api';
import { MediaItems } from '@/media-card';
import { QuestionControls, type QuestionItem } from '@/question-controls';
import type {
  AnswerWording,
  CountdownWording,
  SettledEnd,
  StatusWording,
} from '@/transcript-model';
import { fillToken } from '@/words';

export type { QuestionItem };

/** How long before the deadline the remaining time is spelled out. */
const COUNTDOWN_MS = 60_000;

/** The platform's own words, drawn when the send set no wording for a settled state
 * or the countdown. */
const ANSWERED_BADGE = 'Answered';
const EXPIRED_BADGE = 'Expired';
const WITHDRAWN_BADGE = 'Closed';
const SESSION_ENDED_BADGE = 'Session ended';
const SECONDS_LEFT = '{seconds} seconds left to answer';
const ONE_SECOND_LEFT = '1 second left to answer';
const UNDER_MINUTE = 'Less than a minute left to answer';
const UNDER_HALF_MINUTE = 'Less than 30 seconds left to answer';
const UNDER_TEN_SECONDS = 'Less than 10 seconds left to answer';

/** The countdown words resolved to the caller's or the platform's own. */
export interface CountdownWords {
  readonly secondsLeft: string;
  readonly oneSecondLeft: string;
  readonly underMinute: string;
  readonly underHalfMinute: string;
  readonly underTenSeconds: string;
}

/** The visitor-facing line for a failed answer send. The answer door's refusal of the
 * answer carries a code: `answer_refused` while the question may be answered again,
 * `answer_retries_spent` once it can no longer be; the send's own sentence for that code
 * (`rejected` / `rejectedFinal`) is drawn with the door's reason filled into its optional
 * `{reason}` token (nothing when the door gave none). Without a sentence for the code,
 * and on every other failure, the line is the error's own message: the route's refusal
 * words, already filled. */
function rejectionMessage(err: unknown, answer: AnswerWording | null | undefined): string {
  if (err instanceof ChatApiError && err.status === 400) {
    const sentence =
      err.code === ANSWER_RETRIES_SPENT_CODE
        ? answer?.rejectedFinal
        : err.code === ANSWER_REFUSED_CODE
          ? answer?.rejected
          : null;
    if (sentence !== null && sentence !== undefined)
      return fillToken(sentence, 'reason', err.reason ?? '').trim();
  }
  return err instanceof Error ? err.message : String(err);
}

/** Resolve each countdown member to the caller's word or the platform's default. */
export function resolveCountdown(countdown: CountdownWording | null | undefined): CountdownWords {
  return {
    secondsLeft: countdown?.secondsLeft ?? SECONDS_LEFT,
    oneSecondLeft: countdown?.oneSecondLeft ?? ONE_SECOND_LEFT,
    underMinute: countdown?.underMinute ?? UNDER_MINUTE,
    underHalfMinute: countdown?.underHalfMinute ?? UNDER_HALF_MINUTE,
    underTenSeconds: countdown?.underTenSeconds ?? UNDER_TEN_SECONDS,
  };
}

interface BadgeWords {
  readonly answered: string;
  readonly expired: string;
  readonly withdrawn: string;
  readonly sessionEnded: string;
}

/** Resolve each settled-state badge to the caller's word or the platform's default. The
 * caller's one word for a question closed without an answer reaches both the withdrawn
 * card and the card an ended session shuts out. */
function resolveBadges(status: StatusWording | null | undefined): BadgeWords {
  return {
    answered: status?.answered ?? ANSWERED_BADGE,
    expired: status?.expired ?? EXPIRED_BADGE,
    withdrawn: status?.closed ?? WITHDRAWN_BADGE,
    sessionEnded: status?.closed ?? SESSION_ENDED_BADGE,
  };
}

export interface QuestionCardProps {
  readonly question: QuestionItem;
  /** How the question ended, from a `chat.answered` or `chat.settled` frame; null while
   * it has not. */
  readonly settled: SettledEnd | null;
  /** Sends one answer to the answer door. Rejects with the visitor-facing reason. */
  readonly onAnswer: (interactionId: string, answer: unknown) => Promise<void>;
  /** Called after an accepted answer so the page can put focus back where the
   * visitor was typing. */
  readonly onAnswered: () => void;
  /** The whole page is out of action (an ended session) — no answer can land. */
  readonly locked: boolean;
}

/** Whole seconds left, floored at zero. */
export function secondsLeft(timeoutAt: string, now: number): number {
  const deadline = Date.parse(timeoutAt);
  if (!Number.isFinite(deadline)) return 0;
  return Math.max(0, Math.ceil((deadline - now) / 1000));
}

/**
 * What a screen reader is told about the time left — COARSE, and empty outside the
 * countdown window. The visible countdown changes every second, and announcing
 * each tick would queue a minute of speech and drown out the transcript's own live
 * region; this string only changes as the remaining time crosses a threshold, and
 * an unchanged string re-renders without announcing again.
 */
export function countdownAnnouncement(remaining: number, words: CountdownWords): string {
  if (remaining <= 0 || remaining >= 60) return '';
  if (remaining >= 30) return words.underMinute;
  if (remaining >= 10) return words.underHalfMinute;
  return words.underTenSeconds;
}

/**
 * The self-rescheduling deadline clock: one timer, rescheduled after each tick.
 * Far from the deadline it sleeps until the countdown window opens; inside it ticks
 * every second; at the deadline it stops. `active` is false for a card that can no
 * longer be answered (settled, or a locked page), so such a card runs no timer.
 */
function useDeadlineClock(timeoutAt: string, active: boolean): number {
  const [now, setNow] = useState<number>(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const left = Date.parse(timeoutAt) - now;
    if (!Number.isFinite(left) || left <= 0) return;
    const delay = left > COUNTDOWN_MS ? left - COUNTDOWN_MS : 1000;
    const timer = setTimeout(() => setNow(Date.now()), delay);
    return () => clearTimeout(timer);
  }, [active, timeoutAt, now]);
  return now;
}

/**
 * Latch focus onto the card when it stops being live under the visitor. Settling
 * takes the controls away; if the visitor was inside them, focus moves to the card
 * — which now reads out the question and the badge that replaced them — rather than
 * falling to `<body>`. Focus is LATCHED as it moves: removing the focused control
 * fires no blur, and by the time the effect runs the control is already gone.
 */
function useSettleFocus(live: boolean): {
  cardRef: RefObject<HTMLDivElement | null>;
  hadFocus: RefObject<boolean>;
} {
  const cardRef = useRef<HTMLDivElement | null>(null);
  const hadFocus = useRef(false);
  const wasLive = useRef(live);
  useEffect(() => {
    if (wasLive.current && !live && hadFocus.current) cardRef.current?.focus();
    wasLive.current = live;
  }, [live]);
  return { cardRef, hadFocus };
}

/** The settled-state badge: answered, expired (past its deadline on the card's own
 * clock), withdrawn, or shut out by an ended session. Each word is the caller's or the
 * platform's own. */
function QuestionBadges({
  settled,
  lapsed,
  locked,
  words,
}: {
  readonly settled: SettledEnd | null;
  readonly lapsed: boolean;
  readonly locked: boolean;
  readonly words: BadgeWords;
}): ReactElement {
  const open = settled === null && !lapsed;
  return (
    <>
      {settled === 'answered' ? <Badge variant="success">{words.answered}</Badge> : null}
      {lapsed ? <Badge variant="warning">{words.expired}</Badge> : null}
      {settled === 'withdrawn' ? <Badge variant="neutral">{words.withdrawn}</Badge> : null}
      {open && locked ? <Badge variant="neutral">{words.sessionEnded}</Badge> : null}
    </>
  );
}

/** The countdown for a live card: the per-second visible text (for the eye, and only
 * inside the last minute) plus the coarser spoken form on its own live region. Each
 * line is the caller's or the platform's own; the visible plural fills its `{seconds}`
 * token with the number remaining. */
function QuestionCountdown({
  remaining,
  words,
}: {
  readonly remaining: number;
  readonly words: CountdownWords;
}): ReactElement {
  return (
    <>
      {remaining <= COUNTDOWN_MS / 1000 ? (
        // Presentational: the per-second text is for the eye. The live region
        // below carries the spoken form, on its own coarser schedule.
        <p className="tcw-countdown" aria-hidden="true">
          {remaining === 1
            ? words.oneSecondLeft
            : words.secondsLeft.split('{seconds}').join(String(remaining))}
        </p>
      ) : null}
      <p className="tai-visually-hidden" role="status">
        {countdownAnnouncement(remaining, words)}
      </p>
    </>
  );
}

export function QuestionCard({
  question,
  settled,
  onAnswer,
  onAnswered,
  locked,
}: QuestionCardProps): ReactElement {
  const [draft, setDraft] = useState('');
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const timeoutAt = question.timeoutAt;

  const now = useDeadlineClock(timeoutAt, settled === null && !locked);
  const remaining = secondsLeft(timeoutAt, now);
  const lapsed = settled === null && remaining === 0;
  const live = settled === null && !lapsed && !locked;

  const status = question.wording?.status;
  const badgeWords = resolveBadges(status);
  const countdownWords = resolveCountdown(status?.countdown);

  const { cardRef, hadFocus } = useSettleFocus(live);

  const submit = useCallback(
    (answer: unknown) => {
      // Sending disables the control the visitor is inside; the browser will not
      // leave focus on a disabled control, so it drops to the document and clears
      // the latch. Whether they were in the card is therefore read HERE, and a
      // refusal puts focus back on the card — where the alert now is — unless the
      // visitor has meanwhile put it somewhere of their own choosing.
      const held = hadFocus.current;
      setSending(true);
      setError(null);
      onAnswer(question.interactionId, answer).then(
        () => {
          setSending(false);
          setDraft('');
          onAnswered();
        },
        (err: unknown) => {
          setSending(false);
          setError(rejectionMessage(err, question.wording?.answer));
          if (held && document.activeElement === document.body) cardRef.current?.focus();
        },
      );
    },
    [onAnswer, onAnswered, question.interactionId, question.wording, cardRef, hadFocus],
  );

  return (
    <div className="tcw-row tcw-row--out tcw-row--start">
      <div
        className="tcw-question"
        ref={cardRef}
        tabIndex={-1}
        onFocus={() => {
          hadFocus.current = true;
        }}
        onBlur={() => {
          hadFocus.current = false;
        }}
      >
        <div className="tcw-question-head">
          <p className="tcw-text">{question.question}</p>
          <QuestionBadges settled={settled} lapsed={lapsed} locked={locked} words={badgeWords} />
        </div>
        {/* Display media rides between the prompt and its controls — the same
         * component a media card uses, so a question's images/links render
         * identically. Shown in every state (settled, expired, locked): the media
         * is context for the prompt, not an answer control. */}
        {question.media !== null ? <MediaItems media={question.media} /> : null}
        {live ? (
          <QuestionControls
            question={question}
            draft={draft}
            onDraft={setDraft}
            sending={sending}
            onSubmit={submit}
          />
        ) : null}
        {live ? <QuestionCountdown remaining={remaining} words={countdownWords} /> : null}
        {error !== null ? (
          <p className="tcw-question-error" role="alert">
            {error}
          </p>
        ) : null}
      </div>
    </div>
  );
}
