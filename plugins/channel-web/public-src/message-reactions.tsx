/**
 * The emoji under one transcript entry: the visitor's own under what the agent sent, with
 * the `React` action that puts and takes them off, and the agent's under the visitor's
 * own message, which are only shown.
 *
 * A chip is drawn from the stream alone: a tap asks the door, and the chip comes or goes
 * with the frame. While that request runs the controls are held with `aria-disabled`,
 * since a browser drops the focus of a natively disabled one.
 */
import { AlertTriangleIcon, Button } from '@tai42/studio-sdk';
import type { KeyboardEvent, ReactElement, RefObject } from 'react';
import { useLayoutEffect, useRef, useState } from 'react';

import { visitorMessage } from '@/api';

/** The emoji a visitor chooses from. */
export const REACTION_CHOICES: readonly string[] = ['👍', '❤️', '😂', '😮', '😢', '🙏'];

/** Puts one emoji on a message, or takes it off. Rejects with the visitor-facing reason. */
export type SendReaction = (messageId: string, emoji: string, removed: boolean) => Promise<void>;

/** An emoji that is no control: the agent's, or the visitor's own once the session ended. */
function ShownReaction({ emoji }: { readonly emoji: string }): ReactElement {
  return (
    <span className="tcw-reaction tcw-reaction--shown" role="img" aria-label={`Reaction ${emoji}`}>
      {emoji}
    </span>
  );
}

/** The agent's emoji under the visitor's own message. */
export function ReceivedReactions({
  emojis,
}: {
  readonly emojis: readonly string[];
}): ReactElement | null {
  if (emojis.length === 0) return null;
  return (
    <div className="tcw-reactions tcw-reactions--in">
      {emojis.map((emoji) => (
        <ShownReaction key={emoji} emoji={emoji} />
      ))}
    </div>
  );
}

/**
 * Hand the focus to `React` when the chip that holds it goes with its frame. Which chip
 * holds it is LATCHED as the focus moves: by the time the effect runs the chip is gone.
 * A layout effect, so the focus is placed before the button's own return of it.
 */
function useChipFocus(
  emojis: readonly string[],
  reactRef: RefObject<HTMLButtonElement | null>,
): RefObject<string | null> {
  const focusedChip = useRef<string | null>(null);
  useLayoutEffect(() => {
    if (focusedChip.current === null || emojis.includes(focusedChip.current)) return;
    focusedChip.current = null;
    reactRef.current?.focus();
  }, [emojis, reactRef]);
  return focusedChip;
}

export interface OwnReactionsProps {
  readonly messageId: string;
  /** The visitor's own emoji on this entry. */
  readonly emojis: readonly string[];
  /** The session ended: the emoji stay, and nothing can be put or taken off. */
  readonly locked: boolean;
  readonly onReact: SendReaction;
}

/** The visitor's own emoji under an entry of the agent's, and the action on them. */
export function OwnReactions({
  messageId,
  emojis,
  locked,
  onReact,
}: OwnReactionsProps): ReactElement {
  const reactRef = useRef<HTMLButtonElement | null>(null);
  const [open, setOpen] = useState(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const focusedChip = useChipFocus(emojis, reactRef);

  const tap = (emoji: string): void => {
    setOpen(false);
    setError(null);
    setSending(true);
    onReact(messageId, emoji, emojis.includes(emoji)).then(
      () => {
        setSending(false);
      },
      (err: unknown) => {
        setSending(false);
        setError(visitorMessage(err));
      },
    );
  };
  const closeOnEscape = (event: KeyboardEvent): void => {
    if (event.key !== 'Escape' || !open) return;
    setOpen(false);
    reactRef.current?.focus();
  };

  return (
    <>
      <div className="tcw-reactions">
        {emojis.map((emoji) =>
          locked ? (
            <ShownReaction key={emoji} emoji={emoji} />
          ) : (
            <Button
              key={emoji}
              type="button"
              variant="secondary"
              className="tcw-reaction"
              aria-label={`Remove your reaction ${emoji}`}
              aria-disabled={sending}
              onClick={() => {
                tap(emoji);
              }}
              onKeyDown={closeOnEscape}
              onFocus={() => {
                focusedChip.current = emoji;
              }}
              onBlur={() => {
                focusedChip.current = null;
              }}
            >
              {emoji}
            </Button>
          ),
        )}
        {locked ? null : (
          <Button
            ref={reactRef}
            type="button"
            variant="ghost"
            className="tcw-react"
            aria-expanded={open}
            aria-disabled={sending}
            onClick={() => {
              setError(null);
              setOpen(!open);
            }}
            onKeyDown={closeOnEscape}
          >
            React
          </Button>
        )}
      </div>
      {open && !locked ? (
        <div className="tcw-reactions" role="group" aria-label="React to this message">
          {REACTION_CHOICES.map((emoji) => (
            <Button
              key={emoji}
              type="button"
              variant="secondary"
              className="tcw-reaction"
              aria-pressed={emojis.includes(emoji)}
              onClick={() => {
                tap(emoji);
                reactRef.current?.focus();
              }}
              onKeyDown={closeOnEscape}
            >
              {emoji}
            </Button>
          ))}
        </div>
      ) : null}
      {error !== null ? (
        <div className="tcw-send-error" role="alert">
          <AlertTriangleIcon aria-hidden="true" />
          <span>{error}</span>
        </div>
      ) : null}
    </>
  );
}
