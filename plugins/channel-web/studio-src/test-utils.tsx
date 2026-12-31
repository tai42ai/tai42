/**
 * Test harness: render the web channel's route panels in the provider stack the Studio
 * supplies — the SDK's `ApiProvider` fed a stub client and the theme, plus (for the
 * panels, which ask what the caller may write) a signed-in `AuthProvider` and the
 * `CapabilityProvider` over the stub's projection. The stub's authed
 * `request` routes each gate, words and settings door (by path and method under the mount base) to
 * a per-door spy with the door's own arguments, and parses the spy's answer with the
 * caller's schema, as the host does.
 */
import {
  type ApiClient,
  ApiProvider,
  AuthProvider,
  CapabilityProvider,
  type ChannelConversationRoute,
  ThemeProvider,
  useCapabilities,
} from '@tai42/studio-sdk';
import { render, type RenderResult } from '@testing-library/react';
import type { ReactElement, ReactNode } from 'react';
import { type Mock, vi } from 'vitest';
import type { z } from 'zod';

import { ChatSettingsPanel } from './ChatSettingsPanel';
import { EntryGatePanel } from './EntryGatePanel';
import { setMountBase } from './mount-base';
import { WordsPanel } from './WordsPanel';

export const MOUNT_BASE = '/api/channels/web';

/** The four gate doors as spies with the door's own arguments. */
export interface GateDoors {
  readonly getGate?: Mock;
  readonly setGate?: Mock;
  readonly mintCode?: Mock;
  readonly revokeCode?: Mock;
}

/** The three words doors as spies with the door's own arguments. */
export interface WordsDoors {
  readonly getWords?: Mock;
  readonly replaceWords?: Mock;
  readonly clearWords?: Mock;
}

/** The three settings doors as spies with the door's own arguments. */
export interface SettingsDoors {
  readonly getSettings?: Mock;
  readonly replaceSettings?: Mock;
  readonly clearSettings?: Mock;
}

type PanelDoors = GateDoors & WordsDoors & SettingsDoors;

interface RequestOptions {
  method?: string;
  body?: unknown;
  signal?: AbortSignal;
}

/** The doors of a record the route sets whole: read, replace and clear on one path. */
interface RecordDoors {
  readonly read: Mock | undefined;
  readonly replace: Mock | undefined;
  readonly clear: Mock | undefined;
}

async function recordAnswer(
  doors: RecordDoors,
  path: string,
  rest: string,
  options: RequestOptions,
): Promise<unknown> {
  const parts = rest.split('/');
  if (parts.length !== 1) throw new Error(`unexpected path ${path}`);
  const identity = decodeURIComponent(parts[0] ?? '');
  const method = options.method ?? 'GET';
  if (method === 'GET') return doors.read?.(identity, options.signal);
  if (method === 'PUT') return doors.replace?.(identity, options.body);
  if (method === 'DELETE') return doors.clear?.(identity);
  throw new Error(`unexpected ${method} ${path}`);
}

async function gateAnswer(
  doors: GateDoors,
  base: string,
  path: string,
  options: RequestOptions,
): Promise<unknown> {
  if (!path.startsWith(`${base}/gates/`)) throw new Error(`unexpected path ${path}`);
  const [identity, codes, codeId] = path
    .slice(`${base}/gates/`.length)
    .split('/')
    .map(decodeURIComponent);
  const method = options.method ?? 'GET';
  if (codes === undefined && method === 'GET') return doors.getGate?.(identity, options.signal);
  if (codes === undefined && method === 'PUT') {
    return doors.setGate?.(identity, (options.body as { enabled: boolean }).enabled);
  }
  if (codeId === undefined && method === 'POST') return doors.mintCode?.(identity, options.body);
  if (method === 'DELETE') return doors.revokeCode?.(identity, codeId);
  throw new Error(`unexpected ${method} ${path}`);
}

/** A stub authed `request` dispatching to the gate, words and settings door spies under `base`. */
export function doorRequest(doors: PanelDoors, base = MOUNT_BASE) {
  const records: Readonly<Record<string, RecordDoors>> = {
    [`${base}/words/`]: {
      read: doors.getWords,
      replace: doors.replaceWords,
      clear: doors.clearWords,
    },
    [`${base}/settings/`]: {
      read: doors.getSettings,
      replace: doors.replaceSettings,
      clear: doors.clearSettings,
    },
  };
  return vi.fn(async (path: string, schema: z.ZodType, options: RequestOptions = {}) => {
    for (const [prefix, record] of Object.entries(records)) {
      if (!path.startsWith(prefix)) continue;
      return schema.parse(await recordAnswer(record, path, path.slice(prefix.length), options));
    }
    return schema.parse(await gateAnswer(doors, base, path, options));
  });
}

export function webRoute(
  overrides: Partial<ChannelConversationRoute> = {},
): ChannelConversationRoute {
  return {
    route_name: 'web-chat',
    door: 'channel:web',
    our_identity: 'web-ident',
    enabled: true,
    target_kind: 'agent',
    target_name: 'assistant',
    start_expr: null,
    reply_expr: null,
    cancel_expr: null,
    resume_expr: null,
    extras_expr: null,
    initial_mode: 'agent',
    callback_url: null,
    connection: null,
    connection_id: null,
    turns_per_hour_override: null,
    answer_retention_ttl_seconds: null,
    working_signal_max_seconds: null,
    reply_texts: null,
    locale: null,
    sync_wait_max_seconds: null,
    pair_code_ttl_seconds: null,
    owed_greeting_ttl_seconds: null,
    max_outbound_chunks: null,
    retry: 'never_reached',
    overlap: { running: 'continue', deliver: 'one', settle_seconds: 0 },
    owner: 'alice',
    runs_as: 'svc-chat',
    runs_as_fingerprint: 'fp-1',
    shared_with: null,
    transferred_at: null,
    transferred_by: null,
    visibility: 'private',
    ...overrides,
  };
}

export function makeCode(overrides: Record<string, unknown> = {}) {
  return {
    code_id: 'c1',
    label: 'newsletter',
    created_at: '2026-08-01T09:00:00Z',
    expires_at: null as string | null,
    ...overrides,
  };
}

/** The caller's capability projection, as `GET /api/auth/me` answers it. */
export type Projection = Awaited<ReturnType<ApiClient['getMe']>>;

/** A projection reaching exactly the given route templates, each by the given methods (a
 *  scoped session). */
export function scopedProjection(routes: Readonly<Record<string, readonly string[]>>): Projection {
  return {
    admin: false,
    routes: Object.entries(routes).map(([path, methods]) => ({ path, methods })),
    route_patterns: [],
  } as unknown as Projection;
}

/** The admin session's total projection. */
export const FULL_PROJECTION: Projection = {
  admin: true,
  routes: [],
  route_patterns: [],
} as unknown as Projection;

type FailedRoll = NonNullable<ReturnType<ApiClient['failedReplyRoll']>>;

/** A door's rejection whose reply carries a roll: the bus was unreachable mid-write. */
export function withFailedRoll(error: Error): Error {
  const roll = {
    summary: {
      status: 'unreachable',
      note: null,
      failures: [],
      error: null,
      awaiting: [],
      restartsPending: [],
      reloadsUnconfirmed: [],
      spanReleaseError: null,
    },
    recycle: null,
  } as FailedRoll;
  return Object.assign(error, { roll });
}

/** A stub client carrying the authed request, the origin the chat link composes on, the
 *  caller's projection, and the failure readers the SDK's `ConfirmDialog` applies to a
 *  rejected action. The doors reject with plain errors, which the host's client reads as
 *  no MCP listing refusal, and as a failed reply roll only when `withFailedRoll` put one
 *  on the error. */
export function stubClient(
  request: ReturnType<typeof doorRequest>,
  baseUrl = '',
  projection: Projection = FULL_PROJECTION,
): ApiClient {
  return {
    baseUrl,
    request,
    getMe: vi.fn().mockResolvedValue(projection),
    isMcpStartingError: () => false,
    isMcpNotLoadedError: () => false,
    failedReplyRoll: (error: { readonly roll?: FailedRoll }) => error.roll ?? null,
  } as unknown as ApiClient;
}

/** Renders its children once the projection is ready, as the host's route-panel slot does. */
function OnceProjected({ children }: { readonly children: ReactNode }): ReactNode {
  const { state } = useCapabilities();
  return state.status === 'ready' ? children : null;
}

/**
 * Render `ui` under the Studio's providers. With `projected`, the stack also carries a
 * signed-in `AuthProvider` and the `CapabilityProvider` over the stub client's projection,
 * and `ui` renders once the projection is ready, as the host's route-panel slot does.
 */
export function renderWithClient(
  ui: ReactElement,
  client: ApiClient,
  { projected = false }: { projected?: boolean } = {},
): RenderResult {
  const themed = (
    <ThemeProvider>{projected ? <OnceProjected>{ui}</OnceProjected> : ui}</ThemeProvider>
  );
  if (!projected) {
    return render(<ApiProvider value={client}>{themed}</ApiProvider>);
  }
  // A signed-in session: the AuthProvider seeds its key from sessionStorage.
  globalThis.sessionStorage.setItem('tai-studio.apiKey', 'test-key');
  return render(
    <AuthProvider>
      <ApiProvider value={client}>
        <CapabilityProvider>{themed}</CapabilityProvider>
      </ApiProvider>
    </AuthProvider>,
  );
}

interface PanelOptions {
  readonly base?: string | null;
  readonly projection?: Projection;
}

/** Render `panel` over the doors' spies under a captured mount base. */
function renderRoutePanel(
  panel: ReactElement,
  doors: PanelDoors,
  { base = MOUNT_BASE, projection }: PanelOptions,
) {
  setMountBase(base);
  const request = doorRequest(doors, base ?? MOUNT_BASE);
  const result = renderWithClient(panel, stubClient(request, '', projection), { projected: true });
  return { ...result, request };
}

/** Render the gate panel for the default web route. */
export function renderPanel(doors: GateDoors, options: PanelOptions = {}) {
  return renderRoutePanel(
    <EntryGatePanel pluginId="tai42_channel_web" route={webRoute()} />,
    doors,
    options,
  );
}

/** Render the words panel for the default web route. */
export function renderWordsPanel(doors: WordsDoors, options: PanelOptions = {}) {
  return renderRoutePanel(
    <WordsPanel pluginId="tai42_channel_web" route={webRoute()} />,
    doors,
    options,
  );
}

/** Render the settings panel for the default web route. */
export function renderSettingsPanel(doors: SettingsDoors, options: PanelOptions = {}) {
  return renderRoutePanel(
    <ChatSettingsPanel pluginId="tai42_channel_web" route={webRoute()} />,
    doors,
    options,
  );
}
