/**
 * The card a section of a web route's drill-in is drawn in, and the shell every section
 * stands in. Where the web channel's routes are not mounted on this deployment the section
 * makes no request and says so. Each section holds its own query cache (the host's is not
 * shared across the plugin boundary) with the host's rule, no retry.
 */
import { Card, EmptyState } from '@tai42/studio-sdk';
import { QueryClientProvider } from '@tanstack/react-query';
import { type CSSProperties, type ReactNode, useState } from 'react';

import { getMountBase } from './mount-base';
import { panelQueryClient } from './query-client';

const headerStyle: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: 'var(--tai-space-3)',
  margin: '0 0 var(--tai-space-4)',
};

const titleStyle: CSSProperties = { margin: 0, fontSize: 'var(--tai-text-lg)' };

export function SectionCard({
  title,
  action,
  children,
}: {
  readonly title: string;
  /** Drawn at the end of the title's line. */
  readonly action?: ReactNode;
  readonly children: ReactNode;
}): ReactNode {
  return (
    <Card>
      <div style={headerStyle}>
        <h2 style={titleStyle}>{title}</h2>
        {action}
      </div>
      {children}
    </Card>
  );
}

export function RouteSection({
  title,
  unavailable,
  children,
}: {
  readonly title: string;
  /** What the section says where the routes are not mounted. */
  readonly unavailable: string;
  /** The section over the mount base. */
  readonly children: (base: string) => ReactNode;
}): ReactNode {
  const base = getMountBase();
  // Held for the life of the mounted section.
  const [queryClient] = useState(panelQueryClient);
  if (base === null) {
    return (
      <SectionCard title={title}>
        <EmptyState title={`${title} unavailable`} description={unavailable} />
      </SectionCard>
    );
  }
  return <QueryClientProvider client={queryClient}>{children(base)}</QueryClientProvider>;
}
