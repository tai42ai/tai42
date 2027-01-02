/**
 * The Connectors screen over the real stack, whose manifest installs the fixture connectors
 * (`build_studio_stack`).
 *
 * A sign-in runs through the real popup: the stub sign-in service redirects back through the
 * deployment's callback bridge, and a consent it denies makes no connection. A connection an
 * administrator shares with everyone is another member's to use: they see it as shared, and a
 * tool they run answers with the field its owner typed, until its owner disconnects it.
 *
 * The connect dialog is driven over each kind of way: a choice of two, a field the service
 * refuses, one with nothing to fill in; a connect link opens it over what its reader holds. An
 * administrator's shared connection gives way to another's, whose owner is told why, and one who
 * may not share with everyone reads the reason. A member who only reads is offered no act.
 */
import assert from 'node:assert/strict';

import { type APIRequestContext, expect, type Locator, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import {
  accountCell,
  API_KEY,
  apiHeaders,
  awaitMutation,
  card,
  connectorRow,
  createMemberSession,
  disconnectOwn,
  emailOf,
  endThingsOf,
  fact,
  holdNext,
  IDP_CONTROL_URL,
  memberOf,
  menuItem,
  nameAccount,
  openConnector,
  openConnectors,
  openConnectorsBeside,
  ownConnections,
  principalId,
  provisionAdminSession,
  runToolAsync,
  secretField,
  seedCredential,
  sharedCell,
  signIn,
  uniq,
} from './helpers';
import { searchAndPick } from './pickers';

const declared = needs(
  'kind:connectors',
  'kind:identity',
  'kind:accounts',
  'mutable',
  'helper:idp',
  'setting:fixture-connector',
);

test.describe('', { tag: declared }, () => {
  /** The fixture connector whose one way signs in at the stub service. */
  const IDP = { connector: 'e2e_idp', service: 'E2E Stub IdP' };
  /** The fixture connector of one form way, whose server's `reflect_env` answers with a field's value. */
  const WIDGETS = { connector: 'e2e_widgets', service: 'E2E Widgets' };
  /** The fixture connector of two ways: a key, and a sign-in at the stub service. */
  const TWO_WAYS = { connector: 'e2e_twoway', service: 'E2E Two Ways' };
  /** The fixture connector of two sub-services, whose one way asks for nothing. */
  const MULTI = { connector: 'e2e_noauth_multi', service: 'E2E No-Auth Multi' };
  /** The fixture connector whose one way asks for an optional plain value. */
  const BETA = { connector: 'e2e_noauth_beta', service: 'E2E No-Auth Beta' };
  /** The fixture connector of a tool item: it has no server, so a connect of it starts none. */
  const TOOLS = { connector: 'e2e_tool', service: 'E2E Connector Tools' };
  /** The fake channel's connector of many accounts, whose service refuses the account `refused-at-verify`. */
  const ACCOUNTS = { connector: 'e2e_external', service: 'e2e-external-channel' };
  /** The client the stub sign-in service knows. */
  const VENDOR_APP = {
    client_id: 'e2e-client',
    client_secret: 'e2e-secret',
    token_endpoint_auth_method: 'client_secret_post',
  };

  /** Give `key`'s member the role `role`, as an administrator does. */
  async function giveRole(request: APIRequestContext, key: string, role: string): Promise<void> {
    const { handle, action_keys: offered } = await memberOf(request, key);
    const catalog = await request.get('/api/auth/member-actions', { headers: apiHeaders() });
    expect(catalog.status(), await catalog.text()).toBe(200);
    const { actions } = (
      (await catalog.json()) as {
        data: { actions: { key: string; scope: string; destructive: boolean }[] };
      }
    ).data;
    const changes = actions.filter(
      (action) =>
        offered.includes(action.key) && action.scope === 'member_row' && !action.destructive,
    );
    expect(changes).toHaveLength(1);
    const [change] = changes;
    assert(change);
    const given = await request.post('/api/auth/member-actions/invoke', {
      headers: apiHeaders(),
      data: { action_key: change.key, target_handle: handle, input: { role } },
    });
    expect(given.status(), await given.text()).toBe(200);
  }

  /** Set the stub service's client on `connector`, as an administrator does. */
  async function setVendorApp(request: APIRequestContext, connector: string): Promise<void> {
    const set = await request.put(`/api/connectors/${connector}/vendor-app`, {
      headers: apiHeaders(),
      data: VENDOR_APP,
    });
    expect(set.status(), await set.text()).toBe(200);
  }

  /** Press `button`, which shares a connection with everyone or unshares it, and see it done. */
  async function pressSharing(
    page: Page,
    button: Locator,
    act: 'share' | 'unshare',
  ): Promise<void> {
    const answered = awaitMutation(page, (r) =>
      new RegExp(`^/api/connections/[^/]+/${act}$`).test(new URL(r.url()).pathname),
    );
    await button.click();
    const answer = await answered;
    expect(answer.status(), await answer.text()).toBe(200);
  }

  /** Press `button`, which opens the connect of `service`, and connect with nothing typed. */
  async function connectAsIs(page: Page, button: Locator, service: string): Promise<void> {
    await button.click();
    const dialog = page.getByRole('dialog', { name: `Connect ${service}` });
    await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect(dialog).toBeHidden({ timeout: 60_000 });
  }

  /** Disconnect `service` from its menu, through the confirmation, which says `lines`. */
  async function disconnect(
    page: Page,
    service: string,
    lines: readonly string[] = [],
  ): Promise<void> {
    await (await menuItem(page, service, 'Disconnect')).click();
    await confirmDisconnect(page, service, lines);
  }

  /** Confirm the open disconnect of `service`, which says `lines`. */
  async function confirmDisconnect(
    page: Page,
    service: string,
    lines: readonly string[],
  ): Promise<void> {
    const dialog = page.getByRole('dialog', { name: `Disconnect ${service}?` });
    for (const line of lines) await expect(dialog).toContainText(line);
    const disconnected = awaitMutation(
      page,
      (r) =>
        /^\/api\/connections\/[^/]+$/.test(new URL(r.url()).pathname) &&
        r.request().method() === 'DELETE',
    );
    await dialog.getByRole('button', { name: 'Disconnect' }).click();
    const deletion = await disconnected;
    expect(deletion.status(), await deletion.text()).toBe(200);
  }

  test.describe('a sign-in through the popup', () => {
    test.beforeEach(async ({ request }) => {
      await disconnectOwn(request, API_KEY);
      await setVendorApp(request, IDP.connector);
    });

    test.afterEach(async ({ request }) => {
      // The denial knob is stack-global and outlives the test that flipped it. The restore is
      // sent first and asserted last, so one that fails does not skip the sweep.
      const allow = await request.post(`${IDP_CONTROL_URL}/_allow`);
      await disconnectOwn(request, API_KEY);
      expect(allow.status()).toBe(200);
    });

    test('connects, then disconnects', async ({ page, request }) => {
      await openConnectors(page, API_KEY);
      const row = connectorRow(page, IDP.service);
      await expect(accountCell(row)).toHaveText('Not connected');
      await row.getByRole('button', { name: `Connect ${IDP.service}` }).click();
      const dialog = page.getByRole('dialog', { name: `Connect ${IDP.service}` });
      await expect(dialog).toContainText('Your connection, used by your agents.');
      await expect(dialog).toContainText(`You will sign in at ${IDP_CONTROL_URL} in a new window.`);
      await signIn(page, dialog);

      await expect(dialog).toBeHidden();
      await expect(page.getByText('Connected.', { exact: true })).toBeVisible();
      await expect(accountCell(row)).toHaveText('Connected');
      await expect(row.getByRole('link', { name: `Manage: ${IDP.service}` })).toBeVisible();
      expect((await ownConnections(request, API_KEY)).map((own) => own.connector_id)).toEqual([
        IDP.connector,
      ]);

      await disconnect(page, IDP.service, [
        'Without another connection, your agents lose its tools.',
        `${IDP.service} is told to revoke the grant where it allows it.`,
      ]);
      await expect(accountCell(row)).toHaveText('Not connected');
      expect(await ownConnections(request, API_KEY)).toEqual([]);
    });

    test('a consent the service denies makes no connection', async ({ page, request }) => {
      const deny = await request.post(`${IDP_CONTROL_URL}/_deny`);
      expect(deny.status()).toBe(200);

      await openConnectors(page, API_KEY);
      const row = connectorRow(page, IDP.service);
      await row.getByRole('button', { name: `Connect ${IDP.service}` }).click();
      const dialog = page.getByRole('dialog', { name: `Connect ${IDP.service}` });
      await signIn(page, dialog);

      await expect(dialog.getByText('Sign-in cancelled.')).toBeVisible();
      expect(await ownConnections(request, API_KEY)).toEqual([]);
    });

    test('a sign-in whose client is removed meanwhile fails and says why', async ({
      page,
      request,
    }) => {
      // The client goes while the person is at the sign-in service.
      await page.context().route(
        (url) => url.href.startsWith(`${IDP_CONTROL_URL}/authorize`),
        async (route) => {
          const removed = await request.delete(`/api/connectors/${IDP.connector}/vendor-app`, {
            headers: apiHeaders(),
          });
          expect(removed.status(), await removed.text()).toBe(200);
          await route.continue();
        },
      );

      await openConnector(page, API_KEY, IDP.connector);
      await card(page, 'Your connection')
        .getByRole('button', { name: 'Connect', exact: true })
        .click();
      const dialog = page.getByRole('dialog', { name: `Connect ${IDP.service}` });
      await signIn(page, dialog, 400);

      await expect(dialog).toContainText(
        `Sign-in failed: the sign-in at ${IDP_CONTROL_URL} needs client credentials: an administrator sets them on the connector`,
      );
      expect(await ownConnections(request, API_KEY)).toEqual([]);
    });

    test('the client an administrator sets signs in, and is owed again once it is removed', async ({
      page,
      request,
    }) => {
      const cleared = await request.delete(`/api/connectors/${IDP.connector}/vendor-app`, {
        headers: apiHeaders(),
      });
      expect(cleared.status(), await cleared.text()).toBe(200);
      const owed = 'An administrator sets client credentials before anyone can sign in.';

      await openConnectors(page, API_KEY);
      const row = connectorRow(page, IDP.service);
      await expect(row).toContainText(owed);
      const form = page.getByRole('dialog', { name: `Client credentials for ${IDP.service}` });
      const clientId = form.getByLabel('Client ID', { exact: true });
      const automatic = form.getByRole('radio', { name: 'Automatic' });
      await (await menuItem(page, IDP.service, 'Client credentials…')).click();
      await expect(form).toContainText(
        `The client you registered at ${IDP.service}'s sign-in service. Its secret is sent to that service alone.`,
      );
      const redirect = form.getByTestId('redirect-uri').first();
      await expect(redirect).toContainText('Redirect URL');
      await expect(redirect).toContainText("Allow this address in the client's redirect settings.");
      await expect(form.getByRole('group', { name: 'Sign-in service' })).toContainText(
        IDP_CONTROL_URL,
      );
      await expect(
        form.getByRole('radiogroup', { name: 'Authentication method' }).getByRole('radio'),
      ).toHaveCount(4);
      await expect(automatic).toBeChecked();
      await expect(form).toContainText('Leave empty for a client without a secret.');
      await clientId.focus();
      await clientId.blur();
      await expect(clientId).toHaveAccessibleDescription('A client ID is required.');
      await form.getByRole('button', { name: 'Cancel' }).click();
      await expect(form).toBeHidden();

      await row.getByRole('link', { name: IDP.service, exact: true }).click();
      const credentials = card(page, 'Client credentials');
      await expect(credentials).toContainText('Not set');
      await expect(credentials).toContainText(
        `The sign-in at ${IDP_CONTROL_URL} offers no automatic registration: register a client there with the redirect URLs below and paste its credentials.`,
      );
      await credentials.getByRole('button', { name: 'Set…' }).click();
      const save = form.getByRole('button', { name: 'Save' });
      await expect(save).toBeDisabled();
      await clientId.fill(VENDOR_APP.client_id);
      await form.getByRole('radio', { name: 'client_secret_basic' }).click();
      await save.click();
      const secret = form.getByLabel('Client secret', { exact: true });
      await expect(secret).toHaveAccessibleDescription(/client_secret_basic needs a client secret/);
      await form.getByRole('radio', { name: VENDOR_APP.token_endpoint_auth_method }).click();
      await secret.fill(VENDOR_APP.client_secret);
      const release = await holdNext(page, `/api/connectors/${IDP.connector}/vendor-app`);
      await save.click();
      await expect(form.getByRole('button', { name: 'Saving…', exact: true })).toBeVisible();
      release();
      await expect(form).toBeHidden();
      await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
      await expect(fact(credentials, 'Client ID')).toHaveText(VENDOR_APP.client_id);
      await expect(fact(credentials, 'Authentication')).toHaveText(
        VENDOR_APP.token_endpoint_auth_method,
      );

      // What is stored is never read back into the form.
      await credentials.getByRole('button', { name: 'Replace…' }).click();
      await expect(clientId).toHaveValue('');
      await expect(automatic).toBeChecked();
      await form.getByRole('button', { name: 'Cancel' }).click();

      const yours = card(page, 'Your connection');
      await expect(yours).toContainText(`You have no connection for ${IDP.service}.`);
      await yours.getByRole('button', { name: 'Connect', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: `Connect ${IDP.service}` });
      await expect(dialog).toContainText('You will sign in at');
      await signIn(page, dialog);
      await expect(dialog).toBeHidden();
      await expect(fact(yours, 'Scopes')).toHaveText('read');

      await credentials.getByRole('button', { name: 'Remove' }).click();
      const removal = page.getByRole('dialog', {
        name: `Remove the client credentials of ${IDP.service}?`,
      });
      await expect(removal).toContainText(
        'New sign-ins no longer use them. Sign-ins made with them fail at their next renewal; their owners connect again once a client stands.',
      );
      await removal.getByRole('button', { name: 'Remove' }).click();
      await expect(page.getByText('Removed.', { exact: true })).toBeVisible();
      await expect(credentials).toContainText('Not set');
      await page.getByRole('main').getByRole('link', { name: 'Connectors', exact: true }).click();
      await expect(row).toContainText(owed);
    });

    test('a connection made by one of two ways is made again by the other', async ({
      page,
      request,
    }) => {
      test.slow();
      await setVendorApp(request, TWO_WAYS.connector);

      await openConnectors(page, API_KEY);
      const row = connectorRow(page, TWO_WAYS.service);
      await row.getByRole('button', { name: `Connect ${TWO_WAYS.service}` }).click();
      const connecting = page.getByRole('dialog', { name: `Connect ${TWO_WAYS.service}` });
      const ways = connecting.getByRole('radiogroup', { name: 'How do you want to connect?' });
      await ways.getByRole('radio', { name: 'Sign in' }).click();
      await expect(connecting).toContainText('You will sign in at');
      await ways.getByRole('radio', { name: 'API key' }).click();
      await connecting.getByRole('button', { name: 'Connect', exact: true }).click();
      await expect(connecting).toContainText('API key is required.');
      await secretField(connecting, 'API key').fill(uniq('value'));
      await connecting.getByRole('button', { name: 'Connect', exact: true }).click();
      await expect(connecting).toBeHidden({ timeout: 60_000 });
      await expect(accountCell(row)).toHaveText('Connected');

      await row.getByRole('link', { name: TWO_WAYS.service, exact: true }).click();
      const yours = card(page, 'Your connection');
      await expect(fact(yours, 'Way')).toHaveText('API key');
      const [before] = await ownConnections(request, API_KEY);
      assert(before, 'the account is connected');
      await yours.getByRole('button', { name: 'Reconnect' }).click();
      const again = page.getByRole('dialog', { name: `Reconnect ${TWO_WAYS.service}` });
      await expect(again.getByText('Connected', { exact: true })).toBeVisible();
      await expect(again.getByRole('radio', { name: 'API key' })).toBeChecked();
      await again.getByRole('radio', { name: 'Sign in' }).click();
      await signIn(page, again);
      await expect(again).toBeHidden();
      await expect(fact(yours, 'Way')).toHaveText('Sign in');
      await expect(fact(yours, 'Scopes')).toHaveText('read');
      expect(await ownConnections(request, API_KEY)).toMatchObject([
        { connection_id: before.connection_id },
      ]);
    });

    test('an account the service refuses is asked again, and one connected is renewed by the same account', async ({
      page,
      request,
    }) => {
      test.slow();
      const account = uniq('account');
      await openConnector(page, API_KEY, ACCOUNTS.connector);
      const yours = card(page, 'Your connections');
      await expect(yours).toContainText(`You have no connections for ${ACCOUNTS.service}.`);
      await yours.getByRole('button', { name: 'Connect', exact: true }).click();
      const connecting = page.getByRole('dialog', { name: `Connect ${ACCOUNTS.service}` });
      const field = connecting.getByLabel('Account', { exact: true });
      const submit = connecting.getByRole('button', { name: 'Connect', exact: true });
      await field.fill('refused-at-verify');
      await submit.click();
      await expect(connecting).toContainText('no such account');
      await field.fill(account);
      await submit.click();
      await expect(connecting).toBeHidden();
      const connection = yours.getByRole('group', { name: account, exact: true });
      await expect(fact(connection, 'Account')).toHaveText(account);
      await expect(fact(connection, 'Credential renewed')).toHaveCount(0);

      await connection.getByRole('button', { name: 'Reconnect' }).click();
      const again = page.getByRole('dialog', { name: `Reconnect ${ACCOUNTS.service}` });
      await expect(again.getByLabel('Account', { exact: true })).toHaveValue(account);
      await again.getByRole('button', { name: 'Reconnect' }).click();
      await expect(again).toBeHidden();
      await expect(fact(connection, 'Credential renewed')).toHaveCount(1);

      await yours.getByRole('button', { name: 'Connect another' }).click();
      await field.fill(account);
      await submit.click();
      await expect(connecting).toContainText(`${account} is already connected`);
      await connecting.getByRole('button', { name: 'Cancel' }).click();

      // A credential the service refuses at a tool's call is counted in the list, which leads to it.
      const [held] = await ownConnections(request, API_KEY);
      assert(held, 'the account is connected');
      const refused = held.connection_id;
      const cause = `the service refused ${account}`;
      expect(
        await runToolAsync(request, 'e2e_external_credential_refused', {
          connection: refused,
          text: cause,
        }),
      ).toEqual({ written: refused });
      await page.goto('/connectors');
      const row = connectorRow(page, ACCOUNTS.service);
      await expect(accountCell(row)).toContainText('1 connection');
      await expect(accountCell(row)).toContainText('· 1 need attention');
      await row.getByRole('link', { name: `Manage: ${ACCOUNTS.service}` }).click();
      await expect(connection).toContainText('Error');
      await expect(connection).toContainText(cause);

      await connection.getByRole('button', { name: 'Disconnect' }).click();
      await page
        .getByRole('dialog', { name: `Disconnect ${account}?` })
        .getByRole('button', { name: 'Disconnect' })
        .click();
      await expect(yours).toContainText(`You have no connections for ${ACCOUNTS.service}.`);
    });

    test('a sub-service is turned off on the page and on again from the list', async ({ page }) => {
      test.slow();
      /** The answer of the save a box's change sends. */
      const saved = async (change: () => Promise<void>): Promise<void> => {
        const saving = awaitMutation(page, (r) =>
          /^\/api\/connections\/[^/]+\/sub-services$/.test(new URL(r.url()).pathname),
        );
        await change();
        const answer = await saving;
        expect(answer.status(), await answer.text()).toBe(200);
      };

      await openConnector(page, API_KEY, MULTI.connector);
      const yours = card(page, 'Your connection');
      await yours.getByRole('button', { name: 'Connect', exact: true }).click();
      const connecting = page.getByRole('dialog', { name: `Connect ${MULTI.service}` });
      await connecting.getByRole('button', { name: 'Connect', exact: true }).click();
      await expect(connecting).toBeHidden({ timeout: 60_000 });
      const alpha = yours.getByRole('checkbox', { name: 'Alpha' });
      const beta = yours.getByRole('checkbox', { name: 'Beta' });
      await expect(beta).toBeChecked();
      await saved(() => beta.click());
      await page.reload();
      await expect(beta).not.toBeChecked();
      await expect(alpha).toBeChecked();

      await page.getByRole('main').getByRole('link', { name: 'Connectors', exact: true }).click();
      const row = connectorRow(page, MULTI.service);
      await row.getByRole('button', { name: `Actions for ${MULTI.service}` }).click();
      await page.getByRole('menuitem', { name: 'Sub-services' }).click();
      const boxes = page.getByRole('dialog', { name: `Sub-services of ${MULTI.service}` });
      await expect(boxes.getByRole('checkbox', { name: 'Beta' })).not.toBeChecked();
      await saved(() => boxes.getByRole('checkbox', { name: 'Beta' }).click());
      await expect(boxes.getByRole('checkbox', { name: 'Beta' })).toBeChecked();
      await boxes.getByRole('button', { name: 'Close' }).click();
    });
  });

  test.describe("a member's own connections", () => {
    let member: string;

    test.beforeEach(async ({ request }) => {
      member = await createMemberSession(request, 'editor');
    });

    test.afterEach(async ({ request }) => {
      // A role given back may reach the server's workers a moment after its answer.
      await expect(() => disconnectOwn(request, member)).toPass({ timeout: 60_000 });
    });

    test('the list is narrowed by what is connected, by kind and by category, and stands as cards on a phone', async ({
      page,
    }) => {
      await openConnectors(page, member);
      await expect(
        page.getByText(
          'Services your agents reach through your accounts. Administrators install connectors from the marketplace; anyone with write access adds a custom connector.',
        ),
      ).toBeVisible();
      const idp = connectorRow(page, IDP.service);
      await expect(idp.getByText('ES', { exact: true })).toBeVisible();
      await expect(idp.getByRole('cell').nth(1)).toHaveText(`Marketplace · ${IDP.connector}`);

      const accounts = connectorRow(page, ACCOUNTS.service);
      await expect(accounts).toContainText('A fake channel whose account is connected');
      await expect(accountCell(accounts)).toHaveText('no connections');
      await expect(sharedCell(accounts)).toHaveText('—');
      await accounts.getByRole('button', { name: `Connect ${ACCOUNTS.service}` }).click();
      const connecting = page.getByRole('dialog', { name: `Connect ${ACCOUNTS.service}` });
      await connecting.getByLabel('Account', { exact: true }).fill(uniq('account'));
      await connecting.getByRole('button', { name: 'Connect', exact: true }).click();
      await expect(connecting).toBeHidden();
      await expect(accountCell(accounts)).toHaveText('1 connection');
      const another = { name: `Connect another: ${ACCOUNTS.service}` };
      await expect(accounts.getByRole('button', another)).toBeVisible();

      const filters = page.getByRole('group', { name: 'Filter connectors' });
      const show = (label: string) =>
        filters.getByRole('radio', { name: label, exact: true }).click();
      await show('Connected');
      await expect(idp).toHaveCount(0);
      await expect(accounts).toBeVisible();
      await show('Not connected');
      await expect(accounts).toHaveCount(0);
      await expect(idp).toBeVisible();
      await show('Custom');
      await expect(idp).toHaveCount(0);
      await expect(accounts).toHaveCount(0);
      await show('All');

      const category = filters.getByRole('combobox', { name: 'Category' });
      await searchAndPick(page, category, 'Search categories', 'data', 'Data');
      await expect(connectorRow(page, WIDGETS.service)).toBeVisible();
      await expect(idp).toHaveCount(0);
      await searchAndPick(page, category, 'Search categories', 'all', 'All categories');
      await expect(idp).toBeVisible();

      await page.setViewportSize({ width: 390, height: 844 });
      await expect(page.getByRole('table', { name: 'Connectors' })).toHaveCount(0);
      const entry = page
        .getByRole('list', { name: 'Connectors', exact: true })
        .getByRole('listitem')
        .filter({ has: page.getByRole('link', { name: ACCOUNTS.service, exact: true }) });
      await expect(entry).toContainText('Your account');
      await expect(entry).toContainText('1 connection');
      await expect(entry.getByRole('button', another)).toBeVisible();
    });

    test('an optional value is read on the page and kept over a reconnect, and the tools are listed again', async ({
      page,
    }) => {
      test.slow();
      const tag = uniq('tag');
      const link = `/connectors/${BETA.connector}?connect=1`;
      await seedCredential(page, member);
      await page.goto(link);
      const connecting = page.getByRole('dialog', { name: `Connect ${BETA.service}` });
      await connecting.getByLabel('Beta tag (optional)', { exact: true }).fill(tag);
      await connecting.getByRole('button', { name: 'Connect', exact: true }).click();
      await expect(connecting).toBeHidden({ timeout: 60_000 });
      await expect(page).not.toHaveURL(/connect=1/);
      const yours = card(page, 'Your connection');
      await expect(fact(yours, 'Beta tag')).toHaveText(tag);
      const about = card(page, 'About');
      await expect(fact(about, 'Plugin')).toHaveText(BETA.connector);
      await expect(fact(about, 'Item')).toHaveText(BETA.connector);
      await expect(fact(about, 'Default')).toHaveText('stdio');
      await expect(card(page, 'Tools')).toContainText(`${BETA.connector}__reflect_env`);

      // The listing is held on its way until the button is seen to say that it runs.
      const release = await holdNext(page, /^\/api\/connections\/[^/]+\/list-tools$/);
      const listing = awaitMutation(page, (r) => new URL(r.url()).pathname.endsWith('/list-tools'));
      await yours.getByRole('button', { name: 'List tools again' }).click();
      await expect(yours.getByRole('button', { name: 'Listing…' })).toBeVisible();
      release();
      const listed = await listing;
      expect(listed.status(), await listed.text()).toBe(200);
      await expect(yours.getByRole('button', { name: 'List tools again' })).toBeVisible();

      await page.getByRole('main').getByRole('link', { name: 'Connectors', exact: true }).click();
      const renewed = uniq('tag');
      await (await menuItem(page, BETA.service, 'Reconnect')).click();
      const again = page.getByRole('dialog', { name: `Reconnect ${BETA.service}` });
      const field = again.getByLabel('Beta tag (optional)', { exact: true });
      await expect(field).toHaveValue(tag);
      await field.fill(renewed);
      await again.getByRole('button', { name: 'Reconnect' }).click();
      await expect(again).toBeHidden({ timeout: 60_000 });
      await connectorRow(page, BETA.service)
        .getByRole('link', { name: `Manage: ${BETA.service}` })
        .click();
      await expect(fact(yours, 'Beta tag')).toHaveText(renewed);
      await expect(fact(yours, 'Credential renewed')).toHaveCount(1);

      // The same link opens over the connection there is, and leaves the address as it closes.
      await page.goto(link);
      await expect(field).toHaveValue(renewed);
      await again.getByRole('button', { name: 'Cancel' }).click();
      await expect(again).toBeHidden();
      await expect(page).not.toHaveURL(/connect=1/);
    });

    test('a member left with reading alone sees their connection and may change nothing of it', async ({
      page,
      request,
    }) => {
      test.slow();
      await openConnector(page, member, MULTI.connector);
      const yours = card(page, 'Your connection');
      await connectAsIs(
        page,
        yours.getByRole('button', { name: 'Connect', exact: true }),
        MULTI.service,
      );
      const saving = awaitMutation(page, (r) =>
        new URL(r.url()).pathname.endsWith('/sub-services'),
      );
      await yours.getByRole('checkbox', { name: 'Beta' }).click();
      const saved = await saving;
      expect(saved.status(), await saved.text()).toBe(200);

      const outside = 'is outside your access — it needs write access to connections.';
      await giveRole(request, member, 'viewer');
      try {
        await expect(async () => {
          await page.goto(`/connectors/${MULTI.connector}?connect=1`);
          await expect(page.getByText(`Reconnecting ${MULTI.service} ${outside}`)).toBeVisible();
        }).toPass({ timeout: 60_000 });
        await expect(fact(yours, 'Alpha')).toHaveText('On');
        await expect(fact(yours, 'Beta')).toHaveText('Off');
        await expect(yours).toContainText(
          'Saving sub-services is outside your access — they are shown read-only.',
        );
        await expect(page.getByRole('main').getByRole('button')).toHaveCount(0);

        await page.goto(`/connectors/${WIDGETS.connector}?connect=1`);
        await expect(page.getByText(`Connecting ${WIDGETS.service} ${outside}`)).toBeVisible();
        await expect(page.getByRole('dialog')).toHaveCount(0);
      } finally {
        await giveRole(request, member, 'editor');
      }
    });
  });

  test.describe('what one member gives the others', () => {
    /** The sessions whose things a test makes, each added as the test signs its member in. */
    let makers: string[] = [];

    test.afterEach(async ({ request }) => {
      const ending = makers;
      makers = [];
      for (const key of ending) await endThingsOf(request, key);
    });

    /** `key`'s session, its things ended with the test. */
    function making(key: string): string {
      makers.push(key);
      return key;
    }

    test('a connection shared with everyone runs its tools for another member until it is disconnected', async ({
      page,
      request,
      browser,
    }) => {
      const maker = making(await provisionAdminSession(request));
      const member = await createMemberSession(request, 'editor');
      const apiKey = uniq('value');

      // The connect link lands on the connector's page with its dialog open.
      await seedCredential(page, maker);
      await page.goto(`/connectors/${WIDGETS.connector}?connect=1`);
      const dialog = page.getByRole('dialog', { name: `Connect ${WIDGETS.service}` });
      await dialog.getByLabel('API key', { exact: true }).fill(apiKey);
      await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
      await expect(dialog).toBeHidden({ timeout: 60_000 });
      await expect(page.getByText('Connected.', { exact: true })).toBeVisible();

      await pressSharing(
        page,
        await menuItem(page, WIDGETS.service, 'Share with everyone'),
        'share',
      );
      await expect(page.getByRole('region', { name: 'Shared connection' })).toContainText(
        'Yours is the shared connection.',
      );

      // The member holds none of their own and reads the shared one.
      const beside = await openConnectorsBeside(browser, member);
      const row = connectorRow(beside, WIDGETS.service);
      await expect(accountCell(row)).toHaveText('Not connected');
      await expect(sharedCell(row)).toContainText('Shared');
      await expect(sharedCell(row)).toContainText('Connected');
      const unnamed = await nameAccount(beside, WIDGETS.connector, 'alice');
      await beside.reload();
      await expect(sharedCell(row)).toContainText('Shared · alice');
      await unnamed();

      // The first run starts the connector's server, which can outlast one run's wait.
      const reflect = () =>
        runToolAsync(request, `${WIDGETS.connector}__reflect_env`, { key: 'e2e_api_key' }, member);
      await expect(async () => {
        expect(await reflect()).toEqual({ value: apiKey });
      }).toPass({ timeout: 60_000 });

      await disconnect(page, WIDGETS.service, [
        'Everyone without another connection, and whoever names it, loses it.',
      ]);
      await expect(page.getByRole('region', { name: 'Shared connection' })).toContainText(
        'No shared connection.',
      );
      await beside.reload();
      await expect(accountCell(row)).toHaveText('Not connected');
      await expect(sharedCell(row)).toHaveText('—');
      await expect(reflect()).rejects.toThrow(
        `ended failed: you have no connection for ${WIDGETS.service}: connect it`,
      );
      await beside.context().close();
    });

    test("an administrator's shared connection gives way to another's, and its owner reads why and connects again", async ({
      page,
      request,
      browser,
    }) => {
      test.slow();
      const first = making(await provisionAdminSession(request));
      const second = making(await provisionAdminSession(request));
      const [firstName, secondName] = [
        await emailOf(request, first),
        await emailOf(request, second),
      ];
      const connect = { name: 'Connect', exact: true };

      await openConnector(page, first, BETA.connector);
      const yours = card(page, 'Your connection');
      const shared = card(page, 'Shared connection');
      const mine = yours.getByRole('group');
      await expect(shared).toContainText('No shared connection.');
      await connectAsIs(page, yours.getByRole('button', connect), BETA.service);
      await pressSharing(
        page,
        shared.getByRole('button', { name: 'Share yours with everyone' }),
        'share',
      );
      await expect(shared).toContainText('Yours is the shared connection.');
      await expect(mine.getByText('Shared', { exact: true })).toBeVisible();

      // One of their own stands beside the one they share, until they disconnect it.
      await connectAsIs(
        page,
        yours.getByRole('button', { name: 'Connect a private connection' }),
        BETA.service,
      );
      await expect(mine).toHaveCount(2);
      await mine
        .filter({ has: page.getByRole('button', { name: 'Share with everyone' }) })
        .getByRole('button', { name: 'Disconnect' })
        .click();
      await confirmDisconnect(page, BETA.service, [
        'Without another connection, your agents lose its tools.',
      ]);
      await expect(mine).toHaveCount(1);

      const again = page.getByRole('dialog', { name: `Reconnect ${BETA.service}` });
      await mine.getByRole('button', { name: 'Reconnect' }).click();
      await expect(again).toContainText(
        'Shared: used by everyone without another connection and whoever names it.',
      );
      await again.getByRole('button', { name: 'Reconnect' }).click();
      await expect(again).toBeHidden({ timeout: 60_000 });
      await expect(fact(mine, 'Credential renewed')).toHaveCount(1);

      // The other administrator uses it until they share one of their own in its place.
      const beside = await openConnectorsBeside(browser, second);
      await connectorRow(beside, BETA.service)
        .getByRole('link', { name: BETA.service, exact: true })
        .click();
      const theirs = card(beside, 'Your connection');
      const standing = card(beside, 'Shared connection');
      await expect(standing).toContainText(`Shared by ${firstName}`);
      await expect(standing).toContainText('Used when you have no connection of your own.');
      await connectAsIs(beside, theirs.getByRole('button', connect), BETA.service);
      const replacing = beside.getByRole('dialog', { name: 'Replace the shared connection?' });
      const unnamed = await nameAccount(beside, BETA.connector, 'alice');
      await beside.reload();
      await (await menuItem(beside, BETA.service, 'Share with everyone')).click();
      await expect(replacing).toContainText(
        `This replaces the shared connection alice, owned by ${firstName}: `,
      );
      await replacing.getByRole('button', { name: 'Cancel' }).click();
      await unnamed();
      await beside.reload();
      await (await menuItem(beside, BETA.service, 'Share with everyone')).click();
      await expect(replacing).toContainText(
        `This replaces the shared connection, owned by ${firstName}: it is revoked, and its owner reads why on their Connectors screen. Everyone without their own connection switches to yours.`,
      );
      await pressSharing(
        beside,
        replacing.getByRole('button', { name: 'Share and replace' }),
        'share',
      );
      await expect(standing).toContainText('Yours is the shared connection.');

      await page.goto('/connectors');
      const row = connectorRow(page, BETA.service);
      const reason = `replaced by ${secondName}'s shared connection on`;
      await expect(accountCell(row)).toContainText('Revoked');
      await expect(accountCell(row)).toContainText(reason);
      await expect(sharedCell(row)).toContainText('Shared');
      await row.getByRole('button', { name: `Reconnect ${BETA.service}` }).click();
      await expect(again).toContainText('Revoked');
      await expect(again).toContainText(reason);
      await again.getByRole('button', { name: 'Reconnect' }).click();
      await expect(again).toBeHidden({ timeout: 60_000 });
      await expect(accountCell(row)).toHaveText('Connected');

      await pressSharing(beside, theirs.getByRole('button', { name: 'Unshare' }), 'unshare');
      await expect(standing).toContainText('No shared connection.');
      await pressSharing(
        beside,
        await menuItem(beside, BETA.service, 'Share with everyone'),
        'share',
      );
      await expect(standing).toContainText('Yours is the shared connection.');
      await pressSharing(beside, await menuItem(beside, BETA.service, 'Unshare'), 'unshare');
      await expect(standing).toContainText('No shared connection.');
      await beside.context().close();
    });

    test('of a connector of many accounts, each one shared is listed to everyone', async ({
      page,
      request,
      browser,
    }) => {
      const maker = making(await provisionAdminSession(request));
      const member = await createMemberSession(request, 'editor');
      const [given, kept] = [uniq('account'), uniq('account')];
      const none = 'No shared connections.';

      await openConnector(page, maker, ACCOUNTS.connector);
      const yours = card(page, 'Your connections');
      const shared = card(page, 'Shared connections');
      const connecting = page.getByRole('dialog', { name: `Connect ${ACCOUNTS.service}` });
      const connect = async (opens: string, account: string): Promise<void> => {
        await yours.getByRole('button', { name: opens, exact: true }).click();
        await connecting.getByLabel('Account', { exact: true }).fill(account);
        await connecting.getByRole('button', { name: 'Connect', exact: true }).click();
        await expect(connecting).toBeHidden();
      };
      await expect(shared).toContainText(none);
      await connect('Connect', given);
      const connection = yours.getByRole('group', { name: given, exact: true });
      await pressSharing(
        page,
        connection.getByRole('button', { name: 'Share with everyone' }),
        'share',
      );
      await expect(shared.getByRole('group', { name: given, exact: true })).toContainText(
        'Shared by you',
      );
      await connect('Connect another', kept);
      await page.getByRole('main').getByRole('link', { name: 'Connectors', exact: true }).click();
      const row = connectorRow(page, ACCOUNTS.service);
      await expect(accountCell(row)).toHaveText('2 connections');
      await expect(sharedCell(row)).toHaveText('1 shared');

      const beside = await openConnectorsBeside(browser, member);
      const listed = connectorRow(beside, ACCOUNTS.service);
      await expect(accountCell(listed)).toHaveText('no connections');
      await expect(sharedCell(listed)).toHaveText('1 shared');
      await listed.getByRole('link', { name: ACCOUNTS.service, exact: true }).click();
      const seen = card(beside, 'Shared connections');
      await expect(seen.getByRole('group', { name: given, exact: true })).toContainText(
        `Shared by ${await emailOf(request, maker)}`,
      );
      await expect(seen.getByRole('group')).toHaveCount(1);

      // The connect link asks for one more account, whatever is connected.
      await page.goto(`/connectors/${ACCOUNTS.connector}?connect=1`);
      await expect(connecting).toContainText('Your connection, used by your agents.');
      await connecting.getByRole('button', { name: 'Cancel' }).click();
      await expect(page).not.toHaveURL(/connect=1/);
      await pressSharing(page, connection.getByRole('button', { name: 'Unshare' }), 'unshare');
      await expect(shared).toContainText(none);
      await beside.reload();
      await expect(seen).toContainText(none);
      await beside.context().close();
    });

    test('sharing with everyone is refused to a key, and to an administrator who may not, with the reason', async ({
      page,
      request,
      browser,
    }) => {
      const administrator = making(await provisionAdminSession(request));
      const limited = await request.put(
        `/api/limits/${await principalId(request, administrator)}`,
        { headers: apiHeaders(), data: { share_with_everyone: false } },
      );
      expect(limited.status(), await limited.text()).toBe(200);
      for (const key of [making(API_KEY), administrator]) {
        const started = await request.post('/api/connections/start', {
          headers: apiHeaders(key),
          data: { connector_id: TOOLS.connector, way: 'token', fields: { token: uniq('value') } },
        });
        expect(started.status(), await started.text()).toBe(200);
      }

      /** The act refused with `refusal` in the row's menu and on the connector's page. */
      const readsRefusal = async (screen: Page, refusal: string): Promise<void> => {
        const item = await menuItem(screen, TOOLS.service, 'Share with everyone');
        await expect(item).toHaveAttribute('aria-disabled', 'true');
        await expect(item).toHaveAccessibleDescription(refusal);
        await screen.keyboard.press('Escape');
        await connectorRow(screen, TOOLS.service)
          .getByRole('link', { name: TOOLS.service, exact: true })
          .click();
        const button = card(screen, 'Shared connection').getByRole('button', {
          name: 'Share yours with everyone',
        });
        await expect(button).toHaveAttribute('aria-disabled', 'true');
        await expect(button).toHaveAccessibleDescription(refusal);
      };
      await openConnectors(page, API_KEY);
      await readsRefusal(page, 'sharing with everyone is done signed in, not with a key');
      const beside = await openConnectorsBeside(browser, administrator);
      await readsRefusal(
        beside,
        `${await emailOf(request, administrator)} may not share with everyone`,
      );
      await beside.context().close();
    });
  });

  test('a member who only reads finds every connector and is offered no act', async ({
    page,
    request,
  }) => {
    await openConnectors(page, await createMemberSession(request, 'viewer'));
    await expect(
      page.getByText(
        'Connecting a service is outside your access — it needs write access to connections.',
      ),
    ).toBeVisible();
    await expect(page.getByRole('button', { name: 'Add custom connector' })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Browse marketplace' })).toHaveCount(0);
    const list = page.getByRole('table', { name: 'Connectors' });
    await expect(list.getByRole('link', { name: `Details: ${WIDGETS.service}` })).toBeVisible();
    await expect(list.getByRole('button', { name: /^(Connect|Reconnect) / })).toHaveCount(0);

    const search = page.getByPlaceholder('Search connectors', { exact: true });
    await search.fill(uniq('none'));
    await expect(page.getByText('No connectors match.')).toBeVisible();
    await search.fill(WIDGETS.service);
    await expect(list.getByRole('link', { name: /^Details: / })).toHaveCount(1);

    await list.getByRole('link', { name: `Details: ${WIDGETS.service}` }).click();
    await expect(page.getByRole('heading', { name: WIDGETS.service, level: 1 })).toBeVisible();
    await expect(card(page, 'Your connection')).toContainText(
      `You have no connection for ${WIDGETS.service}.`,
    );
    await expect(card(page, 'Shared connection')).toBeVisible();
    await expect(card(page, 'Tools')).toBeVisible();
    await expect(fact(card(page, 'About'), 'Item')).toHaveText(WIDGETS.connector);
    await expect(page.getByRole('main').getByRole('button')).toHaveCount(0);

    await page.goto(`/connectors/${uniq('none')}`);
    await expect(page.getByText('This connector is not yours or does not exist.')).toBeVisible();
  });
});
