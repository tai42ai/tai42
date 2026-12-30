/**
 * The connect ways a service decides, over the real stack, whose manifest installs the fixture
 * connectors (`build_studio_stack`).
 *
 * A way finished on the service's own page is offered while the deployment's setting of it stands:
 * the page opens in a window of its own and asks for the account, so the sign-in waits, and ends
 * by the person's Cancel, by the window's closing, by the service's refusal, or connected. A
 * service that takes nothing is connected by the press alone.
 *
 * The client credentials of a connector whose server names its sign-in services are set over what
 * the server answers: nothing usable, several services to choose from, or no longer the one the
 * stored client is of.
 */
import { expect, type Locator, type Page } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import {
  API_KEY,
  apiHeaders,
  awaitMutation,
  awaitSignInCompletion,
  card,
  disconnectOwn,
  fact,
  IDP_CONTROL_URL,
  OAUTH_MCP_URL,
  openConnector,
  setDeploymentSettings,
  uniq,
} from './helpers';
import { test } from './test';

const declared = needs(
  'kind:connectors',
  'kind:identity',
  'mutable',
  'helper:idp',
  'helper:oauth-mcp-server',
  'setting:fixture-connector',
);

test.describe('', { tag: declared }, () => {
  /** The fake channel's connector, connected on the service's page or by the account's name. */
  const PAGED = { connector: 'e2e_external', service: 'e2e-external-channel' };
  /** The deployment's setting the page's way is offered by. */
  const PAGE_SETTING = 'E2E_EXTERNAL_SERVICE_ID';
  /** The fixture connector of no server, whose one way asks for nothing. */
  const OPEN = { connector: 'e2e_open', service: 'E2E Open Service' };
  /** The fixture connector whose server names the sign-in services it takes. */
  const PAIR = { connector: 'e2e_pair', service: 'E2E Pair' };

  test.describe("on the service's own page", () => {
    test.beforeEach(async ({ request }) => {
      await disconnectOwn(request, API_KEY);
      await setDeploymentSettings(request, { [PAGE_SETTING]: 'relay' });
    });

    test.afterEach(async ({ request }) => {
      await disconnectOwn(request, API_KEY);
      await setDeploymentSettings(request, { [PAGE_SETTING]: '' });
    });

    /** Continue to the service: its page, open in a window of its own and asking for the account. */
    async function openServicePage(page: Page, dialog: Locator): Promise<Page> {
      const opened = page.waitForEvent('popup');
      await dialog.getByRole('button', { name: `Continue to ${PAGED.service}` }).click();
      const service = await opened;
      await expect(service.getByRole('button', { name: 'Connect the account' })).toBeVisible();
      await expect(
        dialog.getByRole('status').filter({ hasText: `Waiting for ${PAGED.service}…` }),
      ).toBeVisible();
      return service;
    }

    /** Give the service's page the account, and see the completion answered `status`. */
    async function giveAccount(
      page: Page,
      service: Page,
      account: string,
      status: number,
    ): Promise<void> {
      const completed = awaitSignInCompletion(page);
      await service.getByLabel('Account').fill(account);
      await service.getByRole('button', { name: 'Connect the account' }).click();
      const done = await completed;
      expect(done.status(), await done.text()).toBe(status);
    }

    test('the sign-in waits for the page, and is cancelled, closed, refused, then connected', async ({
      page,
    }) => {
      test.slow();
      const account = uniq('account');
      await openConnector(page, API_KEY, PAGED.connector);
      const yours = card(page, 'Your connections');
      await yours.getByRole('button', { name: 'Connect', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: `Connect ${PAGED.service}` });
      const ways = dialog.getByRole('radiogroup', { name: 'How do you want to connect?' });
      await expect(
        ways.getByRole('radio', { name: "Connect on the service's page" }),
      ).toBeChecked();
      await expect(
        ways.getByRole('radio', { name: "Connect by the account's name" }),
      ).not.toBeChecked();
      await expect(dialog).toContainText(
        `Continue to ${PAGED.service} and finish there. The connection connects when ${PAGED.service} confirms it.`,
      );

      const cancelled = await openServicePage(page, dialog);
      const gone = cancelled.waitForEvent('close');
      await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
      await gone;
      await expect(dialog).toContainText('Sign-in cancelled.');

      const closed = await openServicePage(page, dialog);
      await expect(dialog).not.toContainText('Sign-in cancelled.');
      await closed.close();
      await expect(dialog).toContainText('Sign-in cancelled.');

      const refused = await openServicePage(page, dialog);
      await giveAccount(page, refused, 'refused-at-exchange', 400);
      await expect(dialog).toContainText('this account may not be connected');

      const connected = await openServicePage(page, dialog);
      await giveAccount(page, connected, account, 200);
      await expect(dialog).toBeHidden();
      const connection = yours.getByRole('group', { name: account, exact: true });
      await expect(fact(connection, 'Way')).toHaveText("Connect on the service's page");
    });
  });

  test('a service that takes nothing is connected by the press alone', async ({
    page,
    request,
  }) => {
    await disconnectOwn(request, API_KEY);
    try {
      await openConnector(page, API_KEY, OPEN.connector);
      const yours = card(page, 'Your connection');
      await expect(yours).toContainText(`You have no connection for ${OPEN.service}.`);
      await yours.getByRole('button', { name: 'Connect', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: `Connect ${OPEN.service}` });
      await expect(dialog).toContainText(`Connecting makes ${OPEN.service} yours to use.`);
      await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
      await expect(dialog).toBeHidden();
      await expect(yours.getByRole('button', { name: 'Disconnect' })).toBeVisible();
    } finally {
      await disconnectOwn(request, API_KEY);
    }
  });

  test.describe('client credentials over the sign-in services the server lists', () => {
    test.afterEach(async ({ request }) => {
      const reset = await request.post(`${OAUTH_MCP_URL}/_control/set`, {
        data: { authorization_servers: null },
      });
      const removed = await request.delete(`/api/connectors/${PAIR.connector}/vendor-app`, {
        headers: apiHeaders(),
      });
      expect(reset.status()).toBe(200);
      // The test that fails before its save leaves none to remove.
      expect([200, 404]).toContain(removed.status());
    });

    test('an administrator reads why none is found, chooses among several, and is told of one no longer listed', async ({
      page,
      request,
    }) => {
      test.slow();
      /** Have the connector's server list `services`. */
      const list = async (services: readonly string[]): Promise<void> => {
        const set = await request.post(`${OAUTH_MCP_URL}/_control/set`, {
          data: { authorization_servers: services },
        });
        expect(set.status(), await set.text()).toBe(200);
      };

      await list([]);
      await openConnector(page, API_KEY, PAIR.connector);
      const credentials = card(page, 'Client credentials');
      await expect(credentials).toContainText('Could not load the client credentials:', {
        timeout: 30_000,
      });
      await expect(credentials.getByRole('button', { name: 'Retry' })).toBeVisible();
      await credentials.getByRole('button', { name: 'Set…' }).click();
      const dialog = page.getByRole('dialog', { name: `Client credentials for ${PAIR.service}` });
      const clientId = dialog.getByLabel('Client ID', { exact: true });
      const save = dialog.getByRole('button', { name: 'Save', exact: true });
      const retry = dialog.getByRole('button', { name: 'Retry' });
      await expect(retry).toBeVisible({ timeout: 30_000 });
      await expect(clientId).toBeDisabled();
      await expect(save).toBeDisabled();

      await list([OAUTH_MCP_URL, IDP_CONTROL_URL]);
      await retry.click();
      const service = dialog.getByRole('combobox', { name: 'Sign-in service' });
      await expect(service).toHaveText('Choose a sign-in service');
      await clientId.fill('relay-client');
      await expect(dialog).toContainText(
        'Choose the sign-in service this client is registered at.',
      );
      await expect(save).toBeDisabled();
      await service.click();
      await expect(page.getByRole('option')).toHaveText([OAUTH_MCP_URL, IDP_CONTROL_URL]);
      await page.getByRole('option', { name: OAUTH_MCP_URL, exact: true }).click();
      await expect(dialog).not.toContainText(
        'Choose the sign-in service this client is registered at.',
      );
      // The service goes from the server's list while the dialog stands.
      await list([IDP_CONTROL_URL]);
      await save.click();
      await expect(service).toHaveAccessibleDescription(
        /^the server does not list the sign-in service /,
      );
      await list([OAUTH_MCP_URL, IDP_CONTROL_URL]);
      // The server's metadata names every method: the refusal of one is the answer's here.
      const refusal = "the sign-in service does not accept the authentication method 'none'";
      const vendorApp = ({ pathname }: URL): boolean =>
        pathname === `/api/connectors/${PAIR.connector}/vendor-app`;
      await page.route(vendorApp, (route) =>
        route.request().method() === 'PUT'
          ? route.fulfill({
              status: 400,
              json: { error: refusal, field: 'token_endpoint_auth_method' },
            })
          : route.fallback(),
      );
      await save.click();
      await expect(
        dialog.getByRole('group', { name: 'Authentication method' }),
      ).toHaveAccessibleDescription(refusal);
      await expect(service).not.toHaveAccessibleDescription(/does not list/);
      await page.unroute(vendorApp);
      const saved = awaitMutation(
        page,
        (r) =>
          new URL(r.url()).pathname === `/api/connectors/${PAIR.connector}/vendor-app` &&
          r.request().method() === 'PUT',
      );
      await save.click();
      const answer = await saved;
      expect(answer.status(), await answer.text()).toBe(200);
      await expect(dialog).toBeHidden();
      await expect(fact(credentials, 'Client ID')).toHaveText('relay-client');

      await list([IDP_CONTROL_URL]);
      await page.reload();
      await credentials.getByRole('button', { name: 'Replace…' }).click();
      const unlisted = dialog.getByRole('alert').filter({
        hasText:
          'The sign-in service these credentials were set for is no longer listed by this server.',
      });
      await expect(unlisted).toContainText(OAUTH_MCP_URL);
      await expect(dialog.getByRole('group', { name: 'Sign-in service' })).toHaveText(
        new RegExp(`${IDP_CONTROL_URL}$`),
      );
    });
  });
});
