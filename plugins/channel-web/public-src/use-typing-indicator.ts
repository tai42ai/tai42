/**
 * The "agent is typing" bubble follows the server's `chat.working` frames: an active
 * frame shows it for the frame's lifetime, a repeated active frame restarts that
 * lifetime, and a stop frame hides it. It also hides on anything that ends the wait —
 * a dead session, or a stream that can no longer carry the reply — and stays hidden
 * until the next frame arrives.
 */
import { useCallback, useEffect, useState } from 'react';

import type { WorkingFrame } from '@/frame-reducer';

export interface TypingIndicator {
  /** Whether the typing bubble is showing. */
  readonly typing: boolean;
  /** Hide the bubble until the next frame — a new conversation. */
  readonly clearTyping: () => void;
}

export function useTypingIndicator(params: {
  working: WorkingFrame | null;
  ended: boolean;
  streamHealthy: boolean;
}): TypingIndicator {
  const { working, ended, streamHealthy } = params;
  // The frame whose bubble is over before a stop frame said so. Each frame is its own
  // object, so a repeated assert shows the bubble again and restarts the lifetime.
  const [over, setOver] = useState<WorkingFrame | null>(null);
  if ((ended || !streamHealthy) && over !== working) setOver(working);

  useEffect(() => {
    if (!working?.active) return;
    const lapse = setTimeout(() => {
      setOver(working);
    }, working.ttlSeconds * 1000);
    return () => {
      clearTimeout(lapse);
    };
  }, [working]);

  const clearTyping = useCallback(() => {
    setOver(working);
  }, [working]);

  return { typing: working?.active === true && over !== working, clearTyping };
}
