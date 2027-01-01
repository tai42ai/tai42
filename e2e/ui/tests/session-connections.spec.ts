/**
 * A session's connections over the real stack, whose manifest installs two fake agent kinds, one
 * of them signing in through a connector of its own.
 *
 * A session whose owner has no sign-in says so and leads to the Connectors screen, where that
 * connector keeps the sign-in's words from its list row to its sign-out; signed in, the session
 * runs. An agent's question to connect links to the connector's page, whose dialog completes it:
 * the page says whether the session goes on, still waits, waits for the person's word, or has let
 * the question go. A call of a connector's tool with no connection says what to connect.
 */
import assert from 'node:assert/strict';

import { type APIRequestContext, expect, type Locator, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { FETCH_STREAMS_TAG } from './engine-tags';
import {
  accountCell,
  API_KEY,
  apiHeaders,
  awaitMutation,
  card,
  connectorRow,
  disconnectOwn,
  menuItem,
  nameAccount,
  ownConnections,
  secretField,
  seedCredential,
  uniq,
} from './helpers';

const declared = needs(
  'kind:connectors',
  'kind:sandbox',
  'mutable',
  'setting:agent-kind:e2e-fake-kind',
  'setting:agent-kind:e2e-signin-kind',
  'setting:connect-ask-step',
  'setting:fixture-connector',
);

test.describe('', { tag: [...declared, FETCH_STREAMS_TAG] }, () => {
  /** The kind that signs in through a connector of its own, which carries its name. */
  const SIGN_IN = { connector: 'e2e_kind_signin', service: 'e2e-signin-kind' };
  const SIGN_IN_LINE = `Your sign-in for sessions of ${SIGN_IN.service}. Each session runs the agent as you.`;

  /** The fixture connector no kind signs in through, which has no server. */
  const TOOLS = { connector: 'e2e_tool', service: 'E2E Connector Tools' };

  /** The sessions a test opened, each with the agent it runs. */
  const opened: { readonly id: string; readonly agent: string }[] = [];

  test.beforeEach(async ({ request }) => {
    await disconnectOwn(request, API_KEY);
  });

  test.afterEach(async ({ request }) => {
    for (const { id, agent } of opened.splice(0)) {
      const closed = await request.post(`/api/sessions/${id}/close`, {
        headers: apiHeaders(),
        data: { force: true },
      });
      expect(closed.ok(), await closed.text()).toBe(true);
      // An agent with a session still closing is refused.
      await expect
        .poll(async () => {
          const deleted = await request.delete(`/api/agents/${agent}`, {
            headers: apiHeaders(),
          });
          return deleted.status();
        })
        .toBe(200);
    }
    await disconnectOwn(request, API_KEY);
  });

  /** Open a session of a new agent of the kind `kind`, idle; its id. */
  async function openSession(
    request: APIRequestContext,
    agent: {
      readonly kind: string;
      readonly tools?: readonly string[];
      readonly kind_settings: Readonly<Record<string, unknown>>;
    },
  ): Promise<string> {
    const name = uniq('assistant').replace('_', '-');
    const made = await request.post('/api/agents', {
      headers: apiHeaders(),
      data: { name, instructions: 'Answer in one line.', ...agent },
    });
    expect(made.ok(), await made.text()).toBe(true);
    const started = await request.post('/api/sessions', {
      headers: apiHeaders(),
      data: { agent: name },
    });
    expect(started.ok(), await started.text()).toBe(true);
    const { id } = ((await started.json()) as { data: { id: string } }).data;
    opened.push({ id, agent: name });
    await expect
      .poll(
        async () => {
          const read = await request.get(`/api/sessions/${id}`, { headers: apiHeaders() });
          expect(read.status(), await read.text()).toBe(200);
          return ((await read.json()) as { data: { state: string } }).data.state;
        },
        { timeout: 60_000 },
      )
      .toBe('idle');
    return id;
  }

  /** Send `text` to the session `id` on its screen. */
  async function send(page: Page, id: string, text: string): Promise<void> {
    await page.goto(`/agents?tab=sessions&session=${id}`);
    await page.getByRole('textbox', { name: 'Message' }).fill(text);
    const sent = awaitMutation(
      page,
      (r) =>
        new URL(r.url()).pathname === `/api/sessions/${id}/input` &&
        r.request().method() === 'POST',
    );
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    const answer = await sent;
    expect(answer.ok(), await answer.text()).toBe(true);
  }

  /** Give the open dialog the key `key`, by the sign-in's own way of it. */
  async function giveKey(dialog: Locator, key: string): Promise<void> {
    await secretField(dialog, 'Key').fill(key);
    await dialog.getByRole('button', { name: 'Sign in', exact: true }).click();
  }

  test('a session with no sign-in leads to it, runs once signed in, and the sign-in ends in its own words', async ({
    page,
    request,
  }) => {
    test.slow();
    await seedCredential(page, API_KEY);
    const session = await openSession(request, {
      kind: SIGN_IN.service,
      kind_settings: { report_credentials: true },
    });
    await send(page, session, 'credentials');
    await expect(page.getByText(/^credential_unresolved: /)).toBeVisible({ timeout: 30_000 });
    const signInRow = page
      .locator('dt')
      .and(page.getByText('Sign-in', { exact: true }))
      .locator('xpath=following-sibling::dd[1]');
    await expect(signInRow).toContainText('Not signed in');
    await expect(signInRow.getByRole('link', { name: 'Sign in', exact: true })).toHaveAttribute(
      'href',
      new RegExp(`/connectors\\?(?=.*connector=${SIGN_IN.connector})(?=.*connect=1)`),
    );

    await page.getByRole('link', { name: 'Open Connectors' }).click();
    const row = connectorRow(page, SIGN_IN.service);
    await expect(row).toContainText(SIGN_IN_LINE);
    await expect(accountCell(row)).toHaveText('Not connected');
    await row.getByRole('button', { name: `Sign in to ${SIGN_IN.service}` }).click();
    const dialog = page.getByRole('dialog', { name: `Sign in to ${SIGN_IN.service}` });
    const ways = dialog.getByRole('radiogroup', { name: 'How do you want to sign in?' });
    await expect(ways.getByRole('radio')).toHaveCount(3);
    await expect(
      ways.getByRole('radio', { name: 'Sign in with a key', exact: true }),
    ).toBeChecked();
    await expect(dialog.getByLabel('Region (optional)', { exact: true })).toBeVisible();
    await giveKey(dialog, uniq('key'));
    await expect(dialog).toBeHidden();
    await expect(page.getByText('Signed in.', { exact: true })).toBeVisible();
    await expect(accountCell(row)).toContainText('Signed in');

    const unnamed = await nameAccount(page, SIGN_IN.connector, 'alice');
    await page.goto('/connectors');
    await expect(accountCell(row)).toContainText('Signed in as alice');
    await unnamed();

    await send(page, session, 'credentials');
    await expect(page.getByText(/e2e_kind_signin\W+form/).first()).toBeVisible({
      timeout: 30_000,
    });
    await expect(signInRow).toHaveText('Signed in');

    await page.goto('/connectors');
    await (await menuItem(page, SIGN_IN.service, 'Details')).click();
    const yours = card(page, 'Your connection');
    await yours.getByRole('button', { name: 'Sign in again' }).click();
    const again = page.getByRole('dialog', { name: `Sign in again to ${SIGN_IN.service}` });
    await expect(again).toContainText('Signed in');
    await expect(again.getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
    await again.getByRole('button', { name: 'Cancel', exact: true }).click();
    await yours.getByRole('button', { name: 'Sign out' }).click();
    const out = page.getByRole('dialog', { name: `Sign out of ${SIGN_IN.service}?` });
    await expect(out).toContainText(
      'This removes your sign-in and revokes its grant at the vendor where the vendor allows it.',
    );
    await out.getByRole('button', { name: 'Sign out' }).click();
    await expect(out).toBeHidden();
    await expect(yours).toContainText(`You have no connection for ${SIGN_IN.service}.`);
    await expect(yours.getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
  });

  for (const { connector, field, connect, reconnect, submit, again, connected } of [
    {
      connector: SIGN_IN.connector,
      field: 'Key',
      connect: `Sign in to ${SIGN_IN.service}`,
      reconnect: `Sign in again to ${SIGN_IN.service}`,
      submit: 'Sign in',
      again: 'Sign in',
      connected: 'Signed in',
    },
    {
      connector: TOOLS.connector,
      field: 'Token',
      connect: `Connect ${TOOLS.service}`,
      reconnect: `Reconnect ${TOOLS.service}`,
      submit: 'Connect',
      again: 'Reconnect',
      connected: 'Connected',
    },
  ]) {
    test(`an agent's question to connect ${connector} is held, then takes the person's word, and one withdrawn says so`, async ({
      page,
      request,
    }) => {
      test.slow();
      await seedCredential(page, API_KEY);
      /** Have an agent ask its owner to connect; the session and the link of its question. */
      const asked = async (): Promise<{ session: string; link: string }> => {
        const session = await openSession(request, {
          kind: 'e2e-fake-kind',
          tools: ['connection_request'],
          kind_settings: {
            call_tool: 'connection_request',
            call_arguments: { connector_id: connector },
          },
        });
        await send(page, session, 'connect');
        const question = page.getByTestId('external-link').getByRole('link');
        await expect(question).toHaveAttribute(
          'href',
          new RegExp(`/connectors/${connector}\\?connect=1&ask=[^&]+$`),
          { timeout: 30_000 },
        );
        return { session, link: (await question.getAttribute('href')) ?? '' };
      };
      const connecting = page.getByRole('dialog', { name: connect });
      const reconnecting = page.getByRole('dialog', { name: reconnect });
      /** Give the open `dialog` the secret `secret` by its button `button`. */
      const give = async (dialog: Locator, secret: string, button: string): Promise<void> => {
        await secretField(dialog, field).fill(secret);
        await dialog.getByRole('button', { name: button, exact: true }).click();
      };

      // The dialog left, the question stays the page's, and what connects next answers it.
      const first = await asked();
      await page.goto(first.link);
      await connecting.getByRole('button', { name: 'Cancel', exact: true }).click();
      await expect(connecting).toBeHidden();
      await expect(page).toHaveURL(/ask=/);
      await card(page, 'Your connection')
        .getByRole('button', { name: submit, exact: true })
        .click();
      await give(connecting, 'connect-ask-hold', submit);
      await expect(
        page.getByText(
          `${connected}. Your session's question is still open: the account is not bound to the session yet.`,
        ),
      ).toBeVisible();
      await expect(connecting).toBeHidden();
      await expect(page).not.toHaveURL(/ask=/);

      await page.goto(first.link);
      await give(reconnecting, 'connect-ask-confirm', again);
      const word = page.getByRole('alert').filter({
        hasText: `${connected}. Your session's question needs your word: Give the session this account?`,
      });
      await expect(word).toBeVisible();
      await expect(word.getByRole('button', { name: 'Dismiss notice' })).toBeVisible();
      await word.getByRole('button', { name: 'Confirm', exact: true }).click();
      await expect(page.getByText(`${connected}. Your session continues.`)).toBeVisible();
      await expect(word).toBeHidden();
      const [connection] = await ownConnections(request, API_KEY);
      assert(connection, 'the account is connected');
      await page.goto(`/agents?tab=sessions&session=${first.session}`);
      await expect(page.getByText(connection.connection_id).first()).toBeVisible({
        timeout: 30_000,
      });
      await expect(page.getByTestId('external-link')).toHaveCount(0);

      const second = await asked();
      await page.goto(second.link);
      await give(reconnecting, 'connect-ask-withdraw', again);
      const ask = new URL(second.link).searchParams.get('ask') ?? '';
      await expect(
        page.getByText(
          `${connected}. The question this answered is no longer open: ask ${ask} was withdrawn (cancelled).`,
        ),
      ).toBeVisible();
    });
  }

  test("a call of a connector's tool with no connection says what to connect", async ({
    page,
    request,
  }) => {
    test.slow();
    await seedCredential(page, API_KEY);
    const session = await openSession(request, {
      kind: 'e2e-fake-kind',
      tools: ['e2e_connection_in_hand'],
      kind_settings: { input_calls: true },
    });
    await send(page, session, JSON.stringify({ tool: 'e2e_connection_in_hand', arguments: {} }));
    await expect(
      page.getByText('you have no connection for E2E Connector Tools: connect it').first(),
    ).toBeVisible({ timeout: 30_000 });
  });
});
