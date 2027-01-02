/**
 * The React binding for one visitor's transcript: it drives {@link streamTranscript}
 * for as long as the page is mounted, folds each frame through {@link applyFrame},
 * and publishes the live state the page renders.
 *
 * A malformed frame is SURFACED as an error, never rendered as a blank bubble and
 * never dropped in silence; one good frame afterwards clears it, because a single
 * bad entry on a healthy stream must not stick.
 */
import { useEffect, useRef, useState } from 'react';

import { applyFrame, type WorkingFrame } from '@/frame-reducer';
import {
  type ChatItem,
  EMPTY_MODEL,
  type MessageReactions,
  type SettledEnd,
  type StreamModel,
} from '@/transcript-model';
import { streamTranscript, type TranscriptSink } from '@/transcript-subscription';

/** The live state of one visitor's transcript. */
export interface ChatStreamState {
  /** The conversation the stream is on, named by the stream door at connect; null until
   * this epoch's first connection. */
  readonly visitorId: string | null;
  readonly items: readonly ChatItem[];
  readonly settled: ReadonlyMap<string, SettledEnd>;
  /** The emoji on each message, by the id a reaction names it by. */
  readonly reactions: ReadonlyMap<string, MessageReactions>;
  /** The latest `chat.working` frame, or null before one arrives. A fresh object
   * per frame, so a repeated assert is a new value. */
  readonly working: WorkingFrame | null;
  readonly connected: boolean;
  /** The replayed backlog has arrived at least once — until then the page shows
   * its loading state rather than an empty conversation. */
  readonly backlogLoaded: boolean;
  readonly error: Error | null;
  /** Terminal: the deployment runs no store, so reconnecting would
   * replay the same 501 forever. */
  readonly disabled: boolean;
  /** Terminal: the session cookie resolves to nothing; only a reload recovers. */
  readonly sessionExpired: boolean;
}

/** A state with the subscription that published it. */
interface PublishedState {
  readonly identity: string;
  readonly epoch: number;
  readonly state: ChatStreamState;
}

const INITIAL_STATE: ChatStreamState = {
  visitorId: null,
  items: EMPTY_MODEL.items,
  settled: EMPTY_MODEL.settled,
  reactions: EMPTY_MODEL.reactions,
  working: null,
  connected: false,
  backlogLoaded: false,
  error: null,
  disabled: false,
  sessionExpired: false,
};

/** The state of one subscription: what it published, or the initial one until it has. */
function stateOf(published: PublishedState, identity: string, epoch: number): ChatStreamState {
  return published.identity === identity && published.epoch === epoch
    ? published.state
    : INITIAL_STATE;
}

/**
 * Subscribe to the visitor's transcript for as long as the page is mounted.
 *
 * `epoch` restarts the subscription from an EMPTY model: rotating the session
 * gives the visitor a new address, so the old conversation's items must not
 * survive into the new one. A reconnect that names another conversation than the one
 * on the page starts from empty for the same reason: the browser's cookie changed under
 * it.
 */
export function useChatStream(identity: string, epoch: number): ChatStreamState {
  const [published, setPublished] = useState<PublishedState>({
    identity,
    epoch,
    state: INITIAL_STATE,
  });
  const modelRef = useRef<StreamModel>(EMPTY_MODEL);

  useEffect(() => {
    const controller = new AbortController();
    modelRef.current = EMPTY_MODEL;
    let streamed: string | null = null;
    const publish = (next: (prev: ChatStreamState) => ChatStreamState): void => {
      setPublished((prev) => ({ identity, epoch, state: next(stateOf(prev, identity, epoch)) }));
    };

    const sink: TranscriptSink = {
      onConnected(visitorId) {
        if (streamed !== null && streamed !== visitorId) {
          modelRef.current = EMPTY_MODEL;
          publish(() => INITIAL_STATE);
        }
        streamed = visitorId;
        publish((prev) => ({ ...prev, visitorId, connected: true, error: null }));
      },
      onFrame(frame) {
        const outcome = applyFrame(modelRef.current, frame);
        if (outcome.kind === 'malformed') {
          publish((prev) => ({
            ...prev,
            error: new Error(`malformed transcript frame: ${outcome.event}`),
          }));
          return;
        }
        if (outcome.kind === 'backlog-done') {
          publish((prev) => ({ ...prev, backlogLoaded: true, error: null }));
          return;
        }
        if (outcome.kind === 'working') {
          publish((prev) => ({ ...prev, working: outcome.working, error: null }));
          return;
        }
        modelRef.current = outcome.model;
        publish((prev) => ({
          ...prev,
          items: outcome.model.items,
          settled: outcome.model.settled,
          reactions: outcome.model.reactions,
          error: null,
        }));
      },
      onDisconnected() {
        publish((prev) => ({ ...prev, connected: false }));
      },
      onError(error) {
        publish((prev) => ({ ...prev, connected: false, error }));
      },
      onSessionExpired(error) {
        publish((prev) => ({ ...prev, connected: false, sessionExpired: true, error }));
      },
      onStoreOff(error) {
        publish((prev) => ({ ...prev, connected: false, disabled: true, error }));
      },
    };

    void streamTranscript(identity, controller.signal, sink);
    return () => {
      controller.abort();
    };
  }, [identity, epoch]);

  return stateOf(published, identity, epoch);
}
