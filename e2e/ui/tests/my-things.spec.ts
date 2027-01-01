/**
 * The My things screen over the real stack: a member's own preset, custom connector, connection
 * and publication stand in one list, narrowed by the kind picked, and nobody else's does; one an
 * administrator disabled says so, a page that holds fewer than all leads to the next, and on a phone
 * each thing is a card. A preset shared from its row is the named member's to run until its owner
 * unshares it, and stays its owner's alone in the list.
 */
import { expect, test, type APIRequestContext, type Locator, type Page } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import {
  API_KEY,
  apiHeaders,
  createMemberSession,
  holdNext,
  principalId,
  runToolAsync,
  seedCredential,
  setDeploymentSettings,
  uniq,
} from './helpers';
import { searchAndPick } from './pickers';

const declared = needs(
  'kind:connectors',
  'kind:identity',
  'kind:accounts',
  'kind:versioning',
  'kind:publishing',
  'probe-tools',
  'mutable',
  'setting:fixture-connector',
);

test.describe('', { tag: declared }, () => {
  /** What a test made over the API and the session it is ended with, the last made first. */
  let made: { readonly path: string; readonly key: string }[] = [];

  test.afterEach(async ({ request }) => {
    const ending = made;
    made = [];
    for (const { path, key } of ending) {
      const deleted = await request.delete(path, { headers: apiHeaders(key) });
      expect(deleted.status(), await deleted.text()).toBe(200);
    }
  });

  /** Make a preset over `e2e_echo` that answers `payload`, `key`'s own. */
  async function createPreset(
    request: APIRequestContext,
    key: string,
    name: string,
    payload: string,
  ): Promise<void> {
    const created = await request.post('/api/presets', {
      headers: apiHeaders(key),
      data: {
        name,
        base_tool: 'e2e_echo',
        description: `echo preset ${name}`,
        fixed_kwargs: { payload },
      },
    });
    expect(created.status(), await created.text()).toBe(200);
    made.unshift({ path: `/api/presets/${name}`, key });
  }

  /** Make a custom connector over an address nothing serves, `key`'s own; its id. */
  async function createConnector(
    request: APIRequestContext,
    key: string,
    name: string,
    displayName: string,
  ): Promise<string> {
    const created = await request.post('/api/connectors', {
      headers: apiHeaders(key),
      data: {
        name,
        display_name: displayName,
        type: 'mcp-url',
        definition: { url: 'http://127.0.0.1:9/mcp' },
        credential: { kind: 'none' },
      },
    });
    expect(created.status(), await created.text()).toBe(201);
    const { id } = ((await created.json()) as { data: { id: string } }).data;
    made.unshift({ path: `/api/connectors/${id}`, key });
    return id;
  }

  /** Connect the fixture connector of one form way as `key`'s principal. */
  async function connectWidgets(request: APIRequestContext, key: string): Promise<void> {
    const started = await request.post('/api/connections/start', {
      headers: apiHeaders(key),
      data: { connector_id: 'e2e_widgets', way: 'key', fields: { e2e_api_key: uniq('value') } },
    });
    expect(started.status(), await started.text()).toBe(200);
    const { connection_id: id } = ((await started.json()) as { data: { connection_id: string } })
      .data;
    made.unshift({ path: `/api/connections/${id}`, key });
  }

  /** Make a publication of files with nothing published in it, `key`'s own. */
  async function createPublication(
    request: APIRequestContext,
    key: string,
    name: string,
  ): Promise<void> {
    const created = await request.post('/api/publications', {
      headers: apiHeaders(key),
      data: { name, kind: 'files' },
    });
    expect(created.status(), await created.text()).toBe(201);
    made.unshift({ path: `/api/publications/${name}`, key });
  }

  /** Open My things as the holder of `key`. */
  async function openMyThings(page: Page, key: string): Promise<void> {
    await seedCredential(page, key);
    await page.goto('/my-things');
    await expect(page.getByRole('heading', { name: 'My things', level: 1 })).toBeVisible();
  }

  /** The list's rows, its header row left out. */
  const thingRows = (page: Page): Locator =>
    page.getByRole('row').filter({ has: page.getByRole('cell') });

  /** The row whose Name cell reads `label`. */
  const thingRow = (page: Page, label: string): Locator =>
    thingRows(page).filter({ has: page.getByRole('cell').filter({ hasText: label }) });

  test('lists what a member owns of every kind and nothing of another member, narrowed by kind', async ({
    page,
    request,
  }) => {
    const member = await createMemberSession(request, 'editor');
    const other = await createMemberSession(request, 'editor');
    const preset = uniq('preset');
    const connector = uniq('alerts');
    const displayName = `Alerts ${connector}`;
    const publication = uniq('publication').replace('_', '-');
    await createPreset(request, member, preset, uniq('payload'));
    const connectorId = await createConnector(request, member, connector, displayName);
    await connectWidgets(request, member);
    await createPublication(request, member, publication);
    await createPreset(request, other, uniq('other'), uniq('payload'));

    // The first read is answered as a store that is down.
    const reads = ({ pathname }: URL): boolean => pathname === '/api/ownership/my-things';
    await page.route(reads, (route) =>
      route.fulfill({ status: 500, json: { error: 'the store is down' } }),
    );
    await openMyThings(page, member);
    await expect(page.getByRole('alert').filter({ hasText: 'the store is down' })).toBeVisible();
    await page.unroute(reads);
    const release = await holdNext(page, '/api/ownership/my-things');
    await page.getByRole('button', { name: 'Retry', exact: true }).click();
    await expect(page.getByTestId('my-things-loading')).toBeVisible();
    release();
    await expect(thingRows(page)).toHaveCount(4);
    await expect(
      page.getByText(
        'Everything you own, of every kind, and who it is shared with. A thing is edited where it was made.',
      ),
    ).toBeVisible();
    await expect(
      page
        .getByRole('navigation', { name: 'Primary' })
        .getByRole('list', { name: 'Capabilities' })
        .getByRole('link')
        .last(),
    ).toHaveText('My things');
    for (const [kind, label] of [
      ['connection', 'E2E Widgets'],
      ['connector', displayName],
      ['preset', preset],
      ['publication', publication],
    ] as const) {
      const cells = thingRow(page, label).getByRole('cell');
      await expect(cells.nth(0)).toHaveText(kind);
      await expect(cells.nth(2)).toHaveText('Private');
    }
    // A thing its list calls by another name carries its own under it.
    await expect(thingRow(page, displayName).getByRole('cell').nth(1)).toContainText(connectorId);
    // A connection is shared where it was made.
    await expect(thingRow(page, displayName).getByRole('button')).toHaveCount(1);
    await expect(thingRow(page, 'E2E Widgets').getByRole('button')).toHaveCount(0);

    const kinds = page.getByRole('combobox', { name: 'Kind', exact: true });
    await expect(kinds).toHaveText('All kinds');
    await searchAndPick(page, kinds, 'Search kinds', 'preset', 'preset');
    await expect(thingRows(page)).toHaveCount(1);
    await expect(thingRow(page, preset)).toBeVisible();
    await searchAndPick(page, kinds, 'Search kinds', 'hook', 'hook');
    await expect(page.getByText('You own no hooks.', { exact: true })).toBeVisible();
    await searchAndPick(page, kinds, 'Search kinds', 'all', 'All kinds');
    await expect(thingRows(page)).toHaveCount(4);

    const badge = 'Disabled by an administrator';
    await expect(page.getByText(badge)).toHaveCount(0);
    const disabled = await request.post(`/api/ownership/team-things/presets/${preset}/disable`, {
      headers: apiHeaders(API_KEY),
    });
    expect(disabled.status(), await disabled.text()).toBe(200);
    await page.reload();
    await expect(thingRow(page, preset).getByText(badge, { exact: true })).toBeVisible();
    await expect(page.getByText(badge)).toHaveCount(1);

    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.getByRole('table')).toHaveCount(0);
    const cards = page.getByRole('list', { name: 'My things', exact: true }).getByRole('listitem');
    await expect(cards).toHaveCount(4);
    const entry = cards.filter({ hasText: preset });
    await expect(entry.getByText('preset', { exact: true })).toBeVisible();
    await expect(entry).toContainText(badge);
    await expect(entry).toContainText('Shared with: Private');
    await expect(entry.getByRole('button', { name: `Actions for ${preset}` })).toBeVisible();
  });

  test.describe('where a page holds two things', () => {
    /** The deployment's setting of how many things a page holds. */
    const PAGE_SETTING = 'TAI_OWNERSHIP_VIEW_PAGE_SIZE';

    test.beforeEach(async ({ request }) => {
      await setDeploymentSettings(request, { [PAGE_SETTING]: '2' });
    });

    test.afterEach(async ({ request }) => {
      await setDeploymentSettings(request, { [PAGE_SETTING]: '' });
    });

    test('the third is shown on asking for more', async ({ page, request }) => {
      test.slow();
      const member = await createMemberSession(request, 'editor');
      const presets = [1, 2, 3].map((place) => uniq(`preset_${String(place)}`));
      for (const preset of presets) await createPreset(request, member, preset, uniq('payload'));

      await openMyThings(page, member);
      await expect(thingRows(page)).toHaveCount(2);
      await expect(thingRow(page, presets[2])).toHaveCount(0);
      const more = page.getByRole('button', { name: 'Show more', exact: true });
      await more.click();
      await expect(thingRows(page)).toHaveCount(3);
      await expect(thingRow(page, presets[2])).toBeVisible();
      await expect(more).toHaveCount(0);
    });
  });

  test('a preset shared by name from its row runs for the member named, until it is unshared', async ({
    page,
    request,
    browser,
  }) => {
    const owner = await createMemberSession(request, 'editor');
    const named = await createMemberSession(request, 'editor');
    const preset = uniq('preset');
    const payload = uniq('payload');
    await createPreset(request, owner, preset, payload);
    const run = { tool_name: preset, arguments: {} };
    const runAnswer = async (): Promise<number> => {
      const answer = await request.post('/api/tool-runs', {
        headers: apiHeaders(named),
        data: run,
      });
      return answer.status();
    };
    expect(await runAnswer()).toBe(404);

    await openMyThings(page, owner);
    const row = thingRow(page, preset);
    const sharedWith = row.getByRole('cell').nth(2);
    const actions = row.getByRole('button', { name: `Actions for ${preset}` });
    const dialog = page.getByRole('dialog', { name: `Share ${preset}` });
    const share = dialog.getByRole('button', { name: 'Share', exact: true });
    const unshare = dialog.getByRole('button', { name: 'Unshare', exact: true });
    const byName = dialog.getByRole('radio', { name: 'Named people' });
    const openShare = async (): Promise<void> => {
      await actions.click();
      await page.getByRole('menuitem', { name: 'Share…' }).click();
      await expect(dialog).toBeVisible();
    };
    // Only an administrator lists people, so a member types the person's id.
    const addPerson = async (id: string): Promise<void> => {
      await dialog.getByLabel('Person id', { exact: true }).fill(id);
      await dialog.getByRole('button', { name: 'Add person' }).click();
    };

    await openShare();
    await expect(dialog).toContainText('Your sessions and connections are never shared.');
    await expect(unshare).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(actions).toBeFocused();

    await openShare();
    await byName.click();
    await expect(share).toBeDisabled();
    const nobody = uniq('nobody');
    await addPerson(nobody);
    await share.click();
    await expect(
      dialog.getByRole('alert').filter({ hasText: `principal ${nobody} does not exist` }),
    ).toBeVisible();
    await dialog.getByRole('button', { name: `Remove person ${nobody}` }).click();
    await addPerson(await principalId(request, named));
    await share.click();
    await expect(dialog).toBeHidden();
    await expect(sharedWith).toHaveText('1 person');

    expect(await runToolAsync(request, preset, {}, named)).toBe(payload);
    const beside = await browser.newContext();
    const theirs = await beside.newPage();
    await openMyThings(theirs, named);
    await expect(theirs.getByText('You own nothing yet.')).toBeVisible();
    await beside.close();

    await openShare();
    await expect(byName).toBeChecked();
    await addPerson(await principalId(request, API_KEY));
    await share.click();
    await expect(dialog).toBeHidden();
    await expect(sharedWith).toHaveText('2 people');
    await openShare();
    await dialog.getByRole('radio', { name: 'Everyone in this deployment' }).click();
    await share.click();
    await expect(dialog).toBeHidden();
    await expect(sharedWith).toHaveText('Everyone');
    await openShare();
    await unshare.click();
    await expect(dialog).toBeHidden();
    await expect(sharedWith).toHaveText('Private');
    await expect.poll(runAnswer).toBe(404);
  });
});
