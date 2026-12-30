/**
 * The full-height body shown when the transcript cannot be presented: a store that
 * is switched off (terminal, no retry, the route's `not_switched_on` word), or a backlog that never arrived (offered a
 * retry that re-opens the stream).
 */
import { ErrorState } from '@tai42/studio-sdk';
import type { ReactElement } from 'react';

import { transportWords } from '@/words';

export function BrokenBody({
  disabled,
  onRetry,
}: {
  readonly disabled: boolean;
  readonly onRetry: () => void;
}): ReactElement {
  return (
    <div className="tcw-centered tcw-centered--grow">
      <ErrorState
        message={
          disabled
            ? transportWords().not_switched_on
            : "We can't reach the conversation right now — it will reconnect on its own."
        }
        {...(disabled ? {} : { onRetry })}
      />
    </div>
  );
}
