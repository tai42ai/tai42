/**
 * The two unobtrusive status pills below the transcript: a spinner while a loaded
 * conversation reconnects, and a warning when a frame on an otherwise-live
 * conversation could not be read (the stream carries on, so something was lost
 * without taking the page away — the hook never drops a bad frame in silence).
 */
import { Spinner } from '@tai42/studio-sdk';
import type { ReactElement } from 'react';

export function ConnectionStatus({
  reconnecting,
  frameDropped,
}: {
  readonly reconnecting: boolean;
  readonly frameDropped: boolean;
}): ReactElement {
  return (
    <>
      <div role="status">
        {reconnecting ? (
          <p className="tcw-pill">
            <span className="tcw-pill-spinner" aria-hidden="true">
              <Spinner label="Reconnecting" />
            </span>
            <span>Reconnecting…</span>
          </p>
        ) : null}
      </div>
      <div role="status">
        {frameDropped ? (
          <p className="tcw-pill tcw-pill--warn">
            <span>Part of this conversation couldn&apos;t be shown.</span>
          </p>
        ) : null}
      </div>
    </>
  );
}
