/**
 * The full-height body shown when the transcript cannot be presented: a store that
 * is switched off (terminal, no retry), or a backlog that never arrived (offered a retry
 * that re-opens the stream).
 */
import { ErrorState } from '@tai42/studio-sdk';
import type { ReactElement } from 'react';

import { replyText } from '@/words';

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
        message={replyText(disabled ? 'not_switched_on' : 'unreachable')}
        {...(disabled ? {} : { onRetry })}
      />
    </div>
  );
}
