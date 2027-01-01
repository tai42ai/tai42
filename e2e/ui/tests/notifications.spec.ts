/**
 * Internal notifications sink + Studio notifications screen. The pytest
 * twin drives `notify_user(channel=None)` → sink → `GET /api/notifications` at
 * the API level across workers (`tests/channels/test_notify.py`); the browser
 * never opened the notifications inbox. Here the builtin `notify_user` USER TOOL
 * is fired with NO channel through the same-origin run-tool door (recording one
 * message to the internal sink), the message is asserted to RENDER in the Studio
 * `/notifications` screen, AND the same-origin `GET /api/notifications` feed door
 * is asserted to carry it — the UI + API twin. The loud negative reads the authed
 * feed door with no credential and asserts it is denied, never a silent empty feed.
 *
 * A notice the platform writes about a thing names it on its card: a conversation route whose
 * connection went with another person's account is told to the route's owner, who reaches the
 * screen by keyboard and reads the notice in the light and the dark theme.
 *
 * The screen is a read-only inbox: it ships no mark-read/dismiss affordance and
 * the sink feed has no delete door, so state is NOT restored — a `uniq()` message
 * keeps the recorded row from colliding with any sibling spec on the shared stack.
 */
import assert from 'node:assert/strict';

import { type APIRequestContext, expect, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import {
  apiHeaders,
  memberOf,
  mintKey,
  provisionAdminSession,
  revokeKey,
  runTool,
  seedCredential,
  uniq,
} from './helpers';

const declared = needs('kind:identity', 'kind:interactions', 'setting:tool:notify_user');

test.describe('', { tag: declared }, () => {
  /** One record the sink feed `GET /api/notifications` exposes under `data.notifications`. */
  interface Notification {
    id: string;
    message: string;
    recipient: string | null;
    created_at: string;
  }

  /** The internal sink feed, newest-first, read through the authed feed door. */
  async function readFeed(request: APIRequestContext): Promise<Notification[]> {
    const res = await request.get('/api/notifications', { headers: apiHeaders() });
    expect(res.status(), await res.text()).toBe(200);
    const body = (await res.json()) as { data: { notifications: Notification[] } };
    return body.data.notifications;
  }

  test('notify_user with no channel records to the internal sink and renders in the notifications screen', async ({
    page,
    request,
  }) => {
    const message = uniq('notify');

    // Fire the builtin notify_user with the channel OMITTED → recorded to the
    // internal notifications sink (never sent over an external channel). The
    // fire-and-forget call returns its confirmation string immediately.
    const result = await runTool(request, 'notify_user', { message });
    expect(JSON.stringify(result)).toContain('internal sink');

    // API: the same-origin authed feed door carries the recorded message.
    await expect
      .poll(async () => (await readFeed(request)).some((n) => n.message === message))
      .toBe(true);

    // UI: the notifications inbox renders the recorded message on a card (the
    // 6.3 sink inbox replaced the table with a card list).
    await seedCredential(page);
    await page.goto('/notifications');
    const card = page
      .getByTestId('notifications-list')
      .getByTestId('notification-card')
      .filter({ hasText: message });
    await expect(card).toBeVisible();
  });

  const told = needs(
    'kind:accounts',
    'kind:connectors',
    'kind:channels:telegram',
    'probe-tools',
    'mutable',
    'setting:CHANNEL_TELEGRAM_API_BASE_URL',
  );
  test.describe('about a route whose connection is gone', { tag: told }, () => {
    /** Connect a bot as the holder of `key` and share it with everyone; its connection's id. */
    async function shareBot(request: APIRequestContext, key: string): Promise<string> {
      const started = await request.post('/api/connections/start', {
        headers: apiHeaders(key),
        data: {
          connector_id: 'telegram',
          way: 'paste',
          fields: { bot_token: `${String(Date.now())}:${uniq('token')}` },
        },
      });
      expect(started.status(), await started.text()).toBe(200);
      const { connection_id: id } = ((await started.json()) as { data: { connection_id: string } })
        .data;
      const shared = await request.post(`/api/connections/${id}/share`, {
        headers: apiHeaders(key),
        data: { with: '*' },
      });
      expect(shared.status(), await shared.text()).toBe(200);
      return id;
    }

    /** Remove `key`'s member with everything they own, as an administrator does. */
    async function removeMember(request: APIRequestContext, key: string): Promise<void> {
      const { handle, action_keys: offered } = await memberOf(request, key);
      const catalog = await request.get('/api/auth/member-actions', { headers: apiHeaders() });
      expect(catalog.status(), await catalog.text()).toBe(200);
      const { actions } = (
        (await catalog.json()) as {
          data: { actions: { key: string; scope: string; destructive: boolean }[] };
        }
      ).data;
      const removals = actions.filter(
        (action) =>
          offered.includes(action.key) && action.scope === 'member_row' && action.destructive,
      );
      expect(removals).toHaveLength(1);
      const [removal] = removals;
      assert(removal);
      const removed = await request.post('/api/auth/member-actions/invoke', {
        headers: apiHeaders(),
        data: { action_key: removal.key, target_handle: handle, input: { owned: 'delete' } },
      });
      expect(removed.status(), await removed.text()).toBe(200);
    }

    test("a route's owner reads which route lost its connection with another person's account", async ({
      page,
      request,
    }) => {
      const other = await provisionAdminSession(request);
      const connection = await shareBot(request, other);
      const runsAs = uniq('route-key');
      await mintKey(request, { userId: runsAs });
      const route = uniq('told-route').replace(/_/g, '-');
      const made = await request.post(`/api/conversations/${route}`, {
        headers: apiHeaders(),
        data: {
          door: 'channel:telegram',
          target_kind: 'tool',
          target_name: 'e2e_record',
          runs_as: runsAs,
          connection_id: connection,
          start_expr: { content: '{key: .message, value: .message}' },
          reply_expr: { content: 'null' },
        },
      });
      expect(made.status(), await made.text()).toBe(200);
      try {
        await removeMember(request, other);

        const message = `connection ${connection} does not exist (deleted). Name another bot on ${route}, or delete it.`;
        await expect
          .poll(async () => (await readFeed(request)).filter((n) => n.message === message).length)
          .toBe(1);

        await page.emulateMedia({ colorScheme: 'light' });
        await seedCredential(page);
        await page.goto('/interactions');
        const link = page
          .getByRole('navigation', { name: 'Primary' })
          .getByRole('link', { name: 'Notifications', exact: true });
        await link.focus();
        await expect(link).toBeFocused();
        await page.keyboard.press('Enter');
        await expect(page).toHaveURL(/\/notifications$/);

        const card = page
          .getByTestId('notifications-list')
          .getByTestId('notification-card')
          .filter({ hasText: message });
        const inks: string[] = [];
        for (const theme of ['light', 'dark'] as const) {
          await page.emulateMedia({ colorScheme: theme });
          await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
          await expect(card).toHaveCount(1);
          await expect(card.getByText(message)).toBeVisible();
          await expect(card.getByTestId('notification-meta')).toContainText(
            `About: routes ${route}`,
          );
          inks.push(await card.evaluate((drawn) => getComputedStyle(drawn).color));
        }
        expect(inks[1]).not.toBe(inks[0]);
      } finally {
        const deleted = await request.delete(`/api/conversations/${route}`, {
          headers: apiHeaders(),
        });
        expect(deleted.status(), await deleted.text()).toBe(200);
        await revokeKey(request, runsAs);
      }
    });
  });

  test('the notifications feed door denies an unauthenticated read', async ({ request }) => {
    // GET /api/notifications matches the studio_authed access-control pattern — a
    // read with no credential is denied loudly (401 unauthenticated / 403
    // unauthorized), never a silent empty feed.
    const res = await request.get('/api/notifications');
    expect([401, 403]).toContain(res.status());
  });

  test('a notify_user form to the internal sink is refused — a form needs a channel to render', async ({
    request,
  }) => {
    // The notifications inbox is a read-only sink: it renders a message, never a fillable form. So a
    // channel-less notify_user carrying a form ``schema`` is refused at the door as a 400 (nothing
    // recorded), never a half-broken card. A form is rendered by a CHANNEL widget instead
    // (form-data-widget.spec.ts), where a per-send ``data``/``pages`` opens prefilled and stepped.
    const res = await request.post('/api/run-tool', {
      headers: apiHeaders(),
      data: {
        tool_name: 'notify_user',
        arguments: {
          message: uniq('sink_form'),
          schema: { type: 'object', properties: { label: { type: 'string' } } },
        },
      },
    });
    expect(res.status()).toBe(400);
    expect((await res.text()).toLowerCase()).toContain('schema');
  });
});
