/**
 * The question-answer, form-submit and message-reaction doors, each guarded against a
 * stale session. The conversation a request belongs to is read before it leaves; a "new
 * conversation" started while it was in flight drops the session it was sent on, so
 * its `session_missing` describes the conversation the visitor just left and must
 * not end the fresh one the rotate just minted, and the conversation a reaction
 * entered is no longer one to follow.
 */
import type { RefObject } from 'react';
import { useCallback } from 'react';

import { answerQuestion, isSessionMissing, reactToMessage, submitForm } from '@/api';
import type { SendReaction } from '@/message-reactions';

export interface AnswerSubmit {
  readonly onAnswer: (interactionId: string, answer: unknown) => Promise<void>;
  readonly onSubmitForm: (token: string, values: Record<string, unknown>) => Promise<void>;
  readonly onReact: SendReaction;
}

export function useAnswerSubmit(params: {
  identity: string;
  generationRef: RefObject<number>;
  onSessionEnded: () => void;
  onEnteredConversation: (visitorId: string) => void;
}): AnswerSubmit {
  const { identity, generationRef, onSessionEnded, onEnteredConversation } = params;

  const guarded = useCallback(
    async <T>(request: () => Promise<T>): Promise<T> => {
      const generation = generationRef.current;
      try {
        return await request();
      } catch (err) {
        if (generationRef.current === generation && isSessionMissing(err)) onSessionEnded();
        throw err;
      }
    },
    [generationRef, onSessionEnded],
  );

  const onAnswer = useCallback<AnswerSubmit['onAnswer']>(
    (interactionId, answer) => guarded(() => answerQuestion(identity, interactionId, answer)),
    [identity, guarded],
  );

  const onSubmitForm = useCallback<AnswerSubmit['onSubmitForm']>(
    (token, values) => guarded(() => submitForm(identity, token, values)),
    [identity, guarded],
  );

  const onReact = useCallback<SendReaction>(
    async (messageId, emoji, removed) => {
      const generation = generationRef.current;
      const visitorId = await guarded(() => reactToMessage(identity, messageId, emoji, removed));
      if (generationRef.current === generation) onEnteredConversation(visitorId);
    },
    [identity, generationRef, guarded, onEnteredConversation],
  );

  return { onAnswer, onSubmitForm, onReact };
}
