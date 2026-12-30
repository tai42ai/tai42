/**
 * The entry-gate panel on a web route's drill-in, the web channel's route-panel
 * contribution: a web route can be gated so its chat page is served only to a navigation
 * carrying a live entry code. The panel reads and changes the gate through the four gate
 * doors, each surfacing its failures LOUDLY here. A caller who may not write a door is not
 * offered it: the switch is held, still showing its state, and Mint and Revoke are left out.
 *
 * Where the web channel's routes are not mounted on this deployment the panel makes no
 * request and says so. The panel holds its own query cache (the host's is not shared
 * across the plugin boundary) carrying the host's rule, no retry, and renders only SDK
 * components and tokens, so it themes with the host in both themes.
 */
import {
  Button,
  Card,
  Checkbox,
  ConfirmDialog,
  EmptyState,
  errorMessage,
  ErrorState,
  type RoutePanelProps,
  Skeleton,
  useCanWrite,
} from '@tai42/studio-sdk';
import { QueryClientProvider } from '@tanstack/react-query';
import { type CSSProperties, type ReactNode, useState } from 'react';

import { EntryCodesTable } from './EntryCodesTable';
import { MintEntryCodeDialog } from './MintEntryCodeDialog';
import { getMountBase } from './mount-base';
import { panelQueryClient } from './query-client';
import { useEntryGate } from './useEntryGate';

const headerStyle: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: 'var(--tai-space-3)',
  margin: '0 0 var(--tai-space-4)',
};

const bodyStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--tai-space-4)',
};

const titleStyle: CSSProperties = { margin: 0, fontSize: 'var(--tai-text-lg)' };

/** The card shown where the web channel's routes are not mounted on this deployment. */
function GateUnavailable(): ReactNode {
  return (
    <Card>
      <div style={headerStyle}>
        <h2 style={titleStyle}>Entry gate</h2>
      </div>
      <EmptyState
        title="Entry gate unavailable"
        description="The web channel's routes are not mounted on this deployment, so its entry gate cannot be read or changed here. Load the web channel to manage entry codes."
      />
    </Card>
  );
}

export function EntryGatePanel({ route }: RoutePanelProps): ReactNode {
  const base = getMountBase();
  // The panel's own query cache, held for the life of the mounted panel.
  const [queryClient] = useState(panelQueryClient);
  if (base === null) return <GateUnavailable />;
  return (
    <QueryClientProvider client={queryClient}>
      <GatePanel base={base} identity={route.our_identity} />
    </QueryClientProvider>
  );
}

function GatePanel({
  base,
  identity,
}: {
  readonly base: string;
  readonly identity: string;
}): ReactNode {
  const [minting, setMinting] = useState(false);
  // The projection lists a door under its route template, not under a route's own identity.
  const canSet = useCanWrite(`${base}/gates/{identity}`, 'PUT');
  const canMint = useCanWrite(`${base}/gates/{identity}/codes`, 'POST');
  const canRevoke = useCanWrite(`${base}/gates/{identity}/codes/{code_id}`, 'DELETE');
  const {
    gate,
    toggleMutation,
    revokeMutation,
    onToggle,
    confirmEnable,
    setConfirmEnable,
    pendingRevoke,
    setPendingRevoke,
  } = useEntryGate(base, identity);

  let body: ReactNode;
  if (gate.isPending) {
    body = <Skeleton height={120} />;
  } else if (gate.isError) {
    body = <ErrorState message={errorMessage(gate.error)} onRetry={() => void gate.refetch()} />;
  } else {
    body = (
      <div style={bodyStyle}>
        <Checkbox
          label="Require an entry code"
          checked={gate.data.enabled}
          aria-disabled={!canSet || toggleMutation.isPending}
          onCheckedChange={onToggle}
        />
        {toggleMutation.isError && !confirmEnable ? (
          <ErrorState message={errorMessage(toggleMutation.error)} />
        ) : null}
        <EntryCodesTable
          codes={gate.data.codes}
          onRevoke={
            canRevoke
              ? (codeId) => {
                  revokeMutation.reset();
                  setPendingRevoke(codeId);
                }
              : null
          }
        />
      </div>
    );
  }

  return (
    <Card>
      <div style={headerStyle}>
        <h2 style={titleStyle}>Entry gate</h2>
        {canMint ? (
          <Button
            variant="primary"
            onClick={() => {
              setMinting(true);
            }}
          >
            Mint entry code
          </Button>
        ) : null}
      </div>
      {body}
      {minting ? (
        <MintEntryCodeDialog
          base={base}
          identity={identity}
          onClose={() => {
            setMinting(false);
          }}
        />
      ) : null}
      {confirmEnable ? (
        <ConfirmDialog
          title="Turn on the entry gate"
          confirmLabel="Turn on anyway"
          pendingLabel="Turning on"
          confirmVariant="primary"
          isPending={toggleMutation.isPending}
          failure={{
            error: toggleMutation.isError ? toggleMutation.error : null,
            scope: 'turn on entry gate',
          }}
          onConfirm={() => {
            toggleMutation.mutate(true);
          }}
          onClose={() => {
            toggleMutation.reset();
            setConfirmEnable(false);
          }}
        >
          <p style={{ margin: 0 }}>
            No live codes exist, so nobody can enter this route until you mint one. Turn the gate on
            anyway?
          </p>
        </ConfirmDialog>
      ) : null}
      {pendingRevoke !== null ? (
        <ConfirmDialog
          title="Revoke entry code"
          confirmLabel="Revoke code"
          pendingLabel="Revoking"
          confirmVariant="danger"
          isPending={revokeMutation.isPending}
          failure={{
            error: revokeMutation.isError ? revokeMutation.error : null,
            scope: 'revoke code',
          }}
          onConfirm={() => {
            revokeMutation.mutate(pendingRevoke);
          }}
          onClose={() => {
            setPendingRevoke(null);
          }}
        >
          <p style={{ margin: 0 }}>
            Revoke this code? New visitors can no longer enter with it. Anyone already let in keeps
            chatting until their session lapses. A revoked code cannot be restored — mint a new one.
          </p>
        </ConfirmDialog>
      ) : null}
    </Card>
  );
}
