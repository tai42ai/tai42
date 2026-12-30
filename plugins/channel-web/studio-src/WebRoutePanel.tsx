/**
 * The web channel's one route panel (the host holds one panel per channel): a web route's
 * drill-in draws the entry-gate, the words and the settings sections, each where the
 * caller's projection reaches that section's routes under the mount base, so a session that
 * may reach only one of them meets no refused request from the others. A full projection
 * reaches them all. Where the web channel's routes are not mounted, every section shows its
 * unavailable card.
 */
import {
  coversAnyRoute,
  isFullProjection,
  type RoutePanelProps,
  Stack,
  useCapabilities,
} from '@tai42/studio-sdk';
import type { ReactNode } from 'react';

import { settingsPrefix } from './chat-settings-client';
import { ChatSettingsPanel } from './ChatSettingsPanel';
import { EntryGatePanel } from './EntryGatePanel';
import { gatePrefix } from './gate-client';
import { getMountBase } from './mount-base';
import { wordsPrefix } from './words-client';
import { WordsPanel } from './WordsPanel';

export function WebRoutePanel(props: RoutePanelProps): ReactNode {
  const base = getMountBase();
  const { state } = useCapabilities();
  if (state.status !== 'ready') {
    throw new Error(`the web route panel rendered without a ready capability projection`);
  }
  const { projection } = state;
  const reaches = (prefix: string): boolean =>
    isFullProjection(projection) || coversAnyRoute(projection, [prefix]);
  const showGate = base === null || reaches(gatePrefix(base));
  const showWords = base === null || reaches(wordsPrefix(base));
  const showSettings = base === null || reaches(settingsPrefix(base));
  return (
    <Stack>
      {showGate ? <EntryGatePanel {...props} /> : null}
      {showWords ? <WordsPanel {...props} /> : null}
      {showSettings ? <ChatSettingsPanel {...props} /> : null}
    </Stack>
  );
}
