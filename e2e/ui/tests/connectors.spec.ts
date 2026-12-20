/**
 * The Connections screen and its connect dialog. The pytest twin proves
 * connect-on-A / complete-on-B + token-encrypted-at-rest against the fixture items and
 * the stub sign-in service (`tests/connections/`); here the real browser drives the
 * screen. The studio stack installs the fixture items' connectors (the `build_studio_stack`
 * manifest), and each test sets the OAuth connector's vendor app through the marketplace
 * before it connects.
 *
 * A connector of one way connects with no chooser: Continue opens the sign-in popup, the
 * threaded stub sign-in redirects back through the deployment's callback bridge, and the
 * connection lands under Your connections (UI and API), then is disconnected from its
 * row's menu. The loud negative scripts the stub to DENY consent (`/_deny`): the popup
 * comes back with an OAuth error, the dialog surfaces the failed sign-in, and no
 * connection is made. A connector of two ways connects through the chooser with the way
 * chosen sent as the body's `way`, and its row names that way. The connect page opens the
 * dialog on the screen for its connector.
 */
import { expect, type APIRequestContext, type Page } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import { apiHeaders, awaitMutation, IDP_CONTROL_URL, seedCredential } from './helpers';
import { test } from './test';

const declared = needs('kind:connectors', 'mutable', 'helper:idp', 'setting:fixture-connector');

test.describe('', { tag: declared }, () => {
  /** The fixture item whose connector signs in at the stub service, and its service name. */
  const IDP = { connector: 'e2e_idp', service: 'E2E Stub IdP' };
  /** The fixture item whose connector declares two ways: an API key, then a sign-in. */
  const TWO_WAYS = { connector: 'e2e_twoway', service: 'E2E Two Ways' };
  /** A fixture item of one form way, the connect page's subject. */
  const WIDGETS = { connector: 'e2e_widgets', service: 'E2E Widgets' };
  /** The vendor app the stub sign-in service knows. */
  const VENDOR_APP = {
    client_id: 'e2e-client',
    client_secret: 'e2e-secret',
    token_endpoint_auth_method: 'client_secret_post',
  };

  interface Listed {
    readonly connection_id: string;
    readonly connector_id: string;
    readonly way: string;
  }

  /** The connections the caller lists, over the same origin. */
  async function listed(request: APIRequestContext): Promise<Listed[]> {
    const res = await request.get('/api/connections', { headers: apiHeaders() });
    expect(res.status(), await res.text()).toBe(200);
    return ((await res.json()) as { data: { items: Listed[] } }).data.items;
  }

  /** Disconnect every connection the caller lists of the fixture connectors these tests make. */
  async function disconnectFixtures(request: APIRequestContext): Promise<void> {
    const ours = new Set([IDP.connector, TWO_WAYS.connector, WIDGETS.connector]);
    for (const item of await listed(request)) {
      if (!ours.has(item.connector_id)) continue;
      const deleted = await request.delete(`/api/connections/${item.connection_id}`, {
        headers: apiHeaders(),
      });
      expect(deleted.status(), await deleted.text()).toBe(200);
    }
  }

  test.beforeEach(async ({ request }) => {
    await disconnectFixtures(request);
    for (const { connector } of [IDP, TWO_WAYS]) {
      const set = await request.put(
        `/api/marketplace/items/${connector}/connectors/${connector}/vendor-app`,
        { headers: apiHeaders(), data: VENDOR_APP },
      );
      expect(set.status(), await set.text()).toBe(200);
    }
  });

  test.afterEach(async ({ request }) => {
    // The denial knob is stack-global and outlives the test that flipped it, so restore the
    // granting default here rather than inside a test body — a test that ends early (a
    // timeout) never reaches its own restore. It is ISSUED first and ASSERTED last, so a
    // restore that answers non-200 still cannot skip the sweep between them.
    const allow = await request.post(`${IDP_CONTROL_URL}/_allow`);
    await disconnectFixtures(request);
    expect(allow.status()).toBe(200);
  });

  /** Open the Connections screen and a service's connect dialog from its card. */
  async function openConnect(page: Page, service: string) {
    await seedCredential(page);
    await page.goto('/connections');
    await page.getByRole('button', { name: `Connect ${service}` }).click();
    return page.getByRole('dialog', { name: `Connect ${service}` });
  }

  /** The Your connections part, one row per connection of the caller's. */
  function yourConnections(page: Page) {
    return page.getByRole('region', { name: 'Your connections' });
  }

  const completion = (page: Page) =>
    awaitMutation(
      page,
      (r) => r.url().includes('/api/connections/oauth/complete') && r.request().method() === 'POST',
    );

  test('a connector of one way connects through the sign-in popup, then disconnects', async ({
    page,
    request,
  }) => {
    const dialog = await openConnect(page, IDP.service);
    // One way: no chooser, the sign-in's body alone.
    await expect(dialog.getByRole('radiogroup')).toHaveCount(0);

    // Continue calls the start, which answers the authorize URL: the popup opens at the stub
    // sign-in, which redirects back through the callback bridge and hands the code to the
    // opener. The popup closes before the completion POST returns, so the wait is armed on
    // that response, the event the list repaint hangs off.
    const completed = completion(page);
    const popupPromise = page.waitForEvent('popup');
    await dialog.getByRole('button', { name: `Continue to ${IDP.service}` }).click();
    const popup = await popupPromise;
    await popup.waitForEvent('close');
    const done = await completed;
    expect(done.status(), await done.text()).toBe(200);
    await expect(page.getByText('Connected.', { exact: true })).toBeVisible();

    // UI: the connection lands under Your connections. API: the same record, over the same
    // origin; the read round-robins across the MULTIWORKER(2) port, so it is polled.
    const row = yourConnections(page).getByRole('row').filter({ hasText: IDP.service });
    await expect(row).toBeVisible();
    await expect
      .poll(async () => (await listed(request)).map((item) => item.connector_id))
      .toContain(IDP.connector);

    // Disconnect from the row's menu, through its confirmation.
    await row.getByRole('button', { name: `Actions for ${IDP.service}` }).click();
    await page.getByRole('menuitem', { name: 'Disconnect' }).click();
    const disconnected = awaitMutation(
      page,
      (r) =>
        /^\/api\/connections\/[^/]+$/.test(new URL(r.url()).pathname) &&
        r.request().method() === 'DELETE',
    );
    await page
      .getByRole('dialog', { name: `Disconnect ${IDP.service}?` })
      .getByRole('button', { name: 'Disconnect' })
      .click();
    const deletion = await disconnected;
    expect(deletion.status(), await deletion.text()).toBe(200);
    await expect(row).toHaveCount(0);
    await expect
      .poll(async () => (await listed(request)).map((item) => item.connector_id))
      .not.toContain(IDP.connector);
  });

  test('a denied authorization surfaces a loud failure and makes no connection', async ({
    page,
    request,
  }) => {
    const deny = await request.post(`${IDP_CONTROL_URL}/_deny`);
    expect(deny.status()).toBe(200);

    const dialog = await openConnect(page, IDP.service);
    // The stub redirects back with error=access_denied; the callback relays it and the app
    // still POSTs the completion (carrying the error), whose answer paints the notice.
    const completed = completion(page);
    const popupPromise = page.waitForEvent('popup');
    await dialog.getByRole('button', { name: `Continue to ${IDP.service}` }).click();
    const popup = await popupPromise;
    await popup.waitForEvent('close');
    const done = await completed;
    expect(done.status(), await done.text()).toBe(200);

    await expect(dialog.locator('[data-kind="cancelled"]')).toBeVisible();
    expect((await listed(request)).map((item) => item.connector_id)).not.toContain(IDP.connector);
  });

  test('a connector of two ways connects through the chooser, the way chosen sent', async ({
    page,
    request,
  }) => {
    const dialog = await openConnect(page, TWO_WAYS.service);
    const chooser = dialog.getByRole('radiogroup', { name: 'How do you want to connect?' });
    // The ways in the connector's order, the first preselected.
    await expect(chooser.getByRole('radio', { name: 'API key' })).toBeChecked();
    await expect(chooser.getByRole('radio', { name: 'Sign in' })).not.toBeChecked();

    await dialog.getByLabel('API key *').fill('e2e-key-value');
    const started = awaitMutation(
      page,
      (r) => new URL(r.url()).pathname === '/api/connections/start' && r.request().method() === 'POST',
    );
    await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
    const start = await started;
    expect(start.status(), await start.text()).toBe(200);
    expect(start.request().postDataJSON()).toEqual({
      connector_id: TWO_WAYS.connector,
      way: 'key',
      fields: { e2e_api_key: 'e2e-key-value' },
    });

    // The row names the way beside the service.
    const row = yourConnections(page).getByRole('row').filter({ hasText: TWO_WAYS.service });
    await expect(row).toContainText('API key');
    const twoWaysWay = async (): Promise<string | undefined> =>
      (await listed(request)).find((item) => item.connector_id === TWO_WAYS.connector)?.way;
    await expect.poll(twoWaysWay).toBe('key');
  });

  test('the connect page opens the connect dialog on the screen for its connector', async ({
    page,
  }) => {
    await seedCredential(page);
    await page.goto(`/connections/connect/${WIDGETS.connector}`);
    const dialog = page.getByRole('dialog', { name: `Connect ${WIDGETS.service}` });
    await expect(dialog).toBeVisible();
    await expect(page).toHaveURL(/\/connections\?connect=e2e_widgets/);
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(page).not.toHaveURL(/connect=/);
  });
});
