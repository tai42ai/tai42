/**
 * The marketplace's connectors over the real stack and a harness-run registry (opt-in:
 * `TAI_E2E_MARKETPLACE=1`).
 *
 * An administrator installs a listing and connects its connector in one dialog on the Connectors
 * screen: a sign-in nobody can use before its client is set asks for it, the choice of who uses
 * the connection is made before it, and leaving at a step keeps what was done. An uninstall says
 * whose connections it ends before it ends them.
 */
import { expect, type APIRequestContext, type Locator, type Page } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import {
  accountCell,
  API_KEY,
  apiHeaders,
  awaitMutation,
  card,
  connectorRow,
  disconnectOwn,
  IDP_CONTROL_URL,
  openConnectors,
  ownConnections,
  provisionAdminSession,
  secretField,
  sendRepeatable,
  sharedCell,
  signIn,
  uniq,
  waitForReloadSettle,
} from './helpers';
import { test } from './test';

const declared = needs(
  'kind:marketplace_store',
  'kind:connectors',
  'kind:accounts',
  'mutable',
  'helper:registry',
  'helper:package-index',
  'helper:idp',
);

test.describe('', { tag: declared }, () => {
  /** The listing whose connector signs in with a client an administrator sets. */
  const IOTA = { ref: 'tai42/iota', connector: 'iota', service: 'Iota' };
  /** The listing whose connector is connected by a form. */
  const KAPPA = { ref: 'tai42/kappa', connector: 'kappa', service: 'Kappa' };
  /** What a connector says while nobody can sign in to it for want of its client. */
  const CLIENT_OWED = 'No one can sign in until an administrator sets client credentials.';

  // An install and an uninstall each end with every worker's reload.
  test.beforeEach(() => {
    test.setTimeout(300_000);
  });

  test.afterEach(async ({ request }) => {
    const read = await sendRepeatable(request, 'get', '/api/marketplace/installed', {
      headers: apiHeaders(),
    });
    expect(read.ok(), await read.text()).toBe(true);
    const { installed } = ((await read.json()) as { data: { installed: { ref: string }[] } }).data;
    for (const { ref } of installed.filter((each) => [IOTA.ref, KAPPA.ref].includes(each.ref))) {
      await uninstall(request, ref);
    }
    await waitForReloadSettle(request);
    // An uninstall revokes a connection and leaves its record.
    await disconnectOwn(request, API_KEY);
  });

  async function uninstall(request: APIRequestContext, ref: string): Promise<void> {
    const gone = await request.post('/api/marketplace/uninstall', {
      headers: apiHeaders(),
      data: { ref },
    });
    expect(gone.ok(), await gone.text()).toBe(true);
  }

  /** Open the dialog of the listing `service` and install it; the dialog, on the step after. */
  async function install(page: Page, service: string): Promise<Locator> {
    const title = `Install and connect ${service}`;
    await card(page, 'Install and connect').getByRole('button', { name: title }).click();
    const dialog = page.getByRole('dialog', { name: title });
    await expect(
      dialog.getByRole('navigation', { name: 'Install and connect steps' }),
    ).toContainText('Who uses it');
    const installed = awaitMutation(
      page,
      (r) =>
        new URL(r.url()).pathname === '/api/marketplace/install' && r.request().method() === 'POST',
    );
    await dialog.getByRole('button', { name: 'Install', exact: true }).click();
    const answer = await installed;
    expect(answer.ok(), await answer.text()).toBe(true);
    return dialog;
  }

  test('an install left before its client is set keeps the connector, which says what it waits for', async ({
    page,
    request,
  }) => {
    await openConnectors(page, await provisionAdminSession(request));
    const dialog = await install(page, IOTA.service);
    await expect(dialog).toContainText(CLIENT_OWED, { timeout: 60_000 });
    await dialog.getByRole('button', { name: 'Install only', exact: true }).click();
    await expect(dialog).toBeHidden();
    const row = connectorRow(page, IOTA.service);
    await expect(row).toContainText('Marketplace · tai42/iota');
    await expect(accountCell(row)).toHaveText('Not connected');
    await expect(
      page.getByRole('button', { name: `Install and connect ${IOTA.service}` }),
    ).toHaveCount(0);

    // The registry lists another connector, so a search that finds none is the answer's here.
    const offers = card(page, 'Install and connect');
    await expect(offers).toBeVisible();
    await page.route(
      ({ pathname }) => pathname === '/api/marketplace/search',
      async (route) => {
        const answer = await route.fetch();
        const { data } = (await answer.json()) as { data: Record<string, unknown> };
        await route.fulfill({
          response: answer,
          json: { data: { ...data, listings: [], total: 0 } },
        });
      },
    );
    const searched = page.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/marketplace/search',
    );
    await page.reload();
    await (await searched).finished();
    await expect(row).toBeVisible();
    await expect(offers).toHaveCount(0);
  });

  test("a listing is installed, given its client, signed in to and made everyone's in one dialog", async ({
    page,
    request,
  }) => {
    await openConnectors(page, await provisionAdminSession(request));
    const dialog = await install(page, IOTA.service);
    await expect(dialog).toContainText(CLIENT_OWED, { timeout: 60_000 });
    await expect(
      dialog.getByRole('navigation', { name: 'Install and connect steps' }),
    ).toContainText('Client credentials');
    await dialog.getByLabel('Client ID', { exact: true }).fill('e2e-client');
    await dialog.getByRole('radio', { name: 'client_secret_post' }).click();
    await secretField(dialog, 'Client secret').fill('e2e-secret');
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();

    const who = dialog.getByRole('radiogroup', { name: 'Who uses it' });
    await expect(who.getByRole('radio', { name: 'Only me', exact: true })).toBeChecked();
    await who.getByRole('radio', { name: 'Everyone in this deployment (shared fallback)' }).click();
    await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect(dialog).toContainText(
      "This connection becomes the deployment's shared fallback: runs of people who have no connection of their own use it.",
    );
    await expect(dialog).toContainText(`You will sign in at ${IDP_CONTROL_URL} in a new window.`);
    await signIn(page, dialog);
    await expect(dialog).toBeHidden();
    await expect(page.getByText('Connected.', { exact: true })).toBeVisible();
    const account = accountCell(connectorRow(page, IOTA.service));
    await expect(account).toContainText('Connected');
    await expect(account).toContainText('Shared');

    // Everyone else falls back on it.
    const other = await page.context().newPage();
    await openConnectors(other, await provisionAdminSession(request));
    const theirs = connectorRow(other, IOTA.service);
    await expect(accountCell(theirs)).toHaveText('Not connected');
    await expect(sharedCell(theirs)).toContainText('Shared');
    await other.close();
  });

  test('a connection made with the install is private, and the uninstall says whose it ends', async ({
    page,
    request,
  }) => {
    const admin = await provisionAdminSession(request);
    await openConnectors(page, admin);
    const dialog = await install(page, KAPPA.service);
    await expect(dialog.getByRole('radio', { name: 'Only me', exact: true })).toBeChecked({
      timeout: 60_000,
    });
    await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect(dialog.getByRole('button', { name: 'Install only', exact: true })).toBeVisible();
    await expect(dialog.getByText('Kappa beta (optional)', { exact: true })).toBeVisible();
    await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect(dialog).toContainText('Kappa alpha is required.');
    await dialog.getByLabel('Kappa alpha', { exact: true }).fill(uniq('value'));
    await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect(dialog).toBeHidden({ timeout: 30_000 });
    const account = accountCell(connectorRow(page, KAPPA.service));
    await expect(account).toContainText('Connected');
    await expect(account).not.toContainText('Shared');
    expect(await ownConnections(request, admin)).toMatchObject([{ connector_id: KAPPA.connector }]);

    const made = await request.post('/api/connections/start', {
      headers: apiHeaders(API_KEY),
      data: {
        connector_id: KAPPA.connector,
        way: 'config',
        fields: { kappa_alpha: uniq('value') },
      },
    });
    expect(made.ok(), await made.text()).toBe(true);

    await page.goto(`/marketplace?plugin=${encodeURIComponent(KAPPA.ref)}`);
    await page.getByRole('button', { name: 'Uninstall', exact: true }).click();
    const confirm = page.getByRole('dialog', { name: 'Uninstall plugin' });
    await expect(confirm).toContainText(
      'This revokes 2 connections of Kappa (1 of other people), who read why on their Connectors screen.',
    );
    const uninstalled = awaitMutation(
      page,
      (r) =>
        new URL(r.url()).pathname === '/api/marketplace/uninstall' &&
        r.request().method() === 'POST',
    );
    await confirm.getByRole('button', { name: 'Uninstall', exact: true }).click();
    const answer = await uninstalled;
    expect(answer.ok(), await answer.text()).toBe(true);
    const receipt = page.getByRole('status').filter({ hasText: `Uninstalled ${KAPPA.ref}` });
    await expect(receipt).toContainText('Revoked 2 connections of Kappa.');
  });
});
