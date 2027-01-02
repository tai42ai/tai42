/**
 * The banner shown once the conversation is TERMINAL for this page: the session
 * cookie is the whole credential, so the only recovery is a reload — which is the
 * one thing that mints a new session. The sentence is the `session_ended` reply.
 */
import type { ReactElement } from 'react';

import { replyText } from '@/words';

export function EndedBanner(): ReactElement {
  return (
    <p className="tcw-banner" role="alert">
      <span>{replyText('session_ended')}</span>
      <button
        type="button"
        className="tcw-banner-action"
        onClick={() => {
          window.location.reload();
        }}
      >
        Reload
      </button>
    </p>
  );
}
