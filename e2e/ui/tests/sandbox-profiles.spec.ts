/**
 * Sandbox profiles over the real stack: the Settings tab that keeps them, and the select that names
 * one on an agent and on a connector whose server runs in a sandbox.
 *
 * An administrator makes a profile in the tab's dialog, a refused value saying so under its field,
 * edits it, shares it by name and deletes it; the deployment's own is edited alone. Whom a profile is
 * shared with reads its limits: another administrator may edit it, a member may do nothing to it. The
 * tab says that it loads, that its read failed and that it holds nothing, in both themes. An agent
 * names a profile in its editor, and a session's page keeps the limits it was opened with.
 */
import { expect, test, type APIRequestContext, type Locator, type Page } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import {
  API_KEY,
  apiHeaders,
  createMemberSession,
  emailOf,
  holdNext,
  openConnectors,
  principalId,
  provisionAdminSession,
  seedCredential,
  setDeploymentSettings,
  uniq,
} from './helpers';
import { searchAndPick } from './pickers';

const PROFILES_PATH = '/api/sandbox/profiles';

const declared = needs('kind:identity', 'kind:accounts', 'kind:sandbox', 'mutable');

interface ProfileLimits {
  readonly network?: 'none' | 'internal' | 'egress';
  readonly disk_class?: string;
  readonly idle_seconds: number;
}

test.describe('', { tag: declared }, () => {
  /** What a test made and the session it is ended with, the last made first. */
  let made: { readonly path: string; readonly key: string }[] = [];

  test.afterEach(async ({ request }) => {
    const ending = made;
    made = [];
    for (const { path, key } of ending) {
      const deleted = await request.delete(path, { headers: apiHeaders(key) });
      expect(deleted.status(), await deleted.text()).toBe(200);
    }
  });

  /** Make a profile of `limits` over the API, `key`'s own, shared with the principals `people`; its name. */
  async function createProfile(
    request: APIRequestContext,
    key: string,
    limits: ProfileLimits,
    people?: readonly string[],
  ): Promise<string> {
    const name = uniq('profile');
    const created = await request.post(PROFILES_PATH, {
      headers: apiHeaders(key),
      data: { name, ...limits, ...(people === undefined ? {} : { with: people }) },
    });
    expect(created.status(), await created.text()).toBe(201);
    made.unshift({ path: `${PROFILES_PATH}/${name}`, key });
    return name;
  }

  /** The profile `name` as `key`'s caller reads it. */
  async function readProfile(
    request: APIRequestContext,
    key: string,
    name: string,
  ): Promise<Record<string, unknown>> {
    const read = await request.get(`${PROFILES_PATH}/${name}`, { headers: apiHeaders(key) });
    expect(read.status(), await read.text()).toBe(200);
    return ((await read.json()) as { data: Record<string, unknown> }).data;
  }

  /** Open the Settings page's Sandbox profiles tab as the holder of `key`. */
  async function openTab(page: Page, key: string): Promise<void> {
    await seedCredential(page, key);
    await page.goto('/settings');
    await page.getByRole('tab', { name: 'Sandbox profiles', exact: true }).click();
    await expect(
      page.getByRole('heading', { name: 'Sandbox profiles', exact: true, level: 3 }),
    ).toBeVisible();
  }

  const profileRow = (page: Page, name: string): Locator =>
    page
      .getByRole('row')
      .filter({ has: page.getByRole('rowheader', { name, exact: true }) });

  /** The limits and the sharing the row of `name` reads, its Actions cell left out. */
  async function expectRow(page: Page, name: string, cells: readonly string[]): Promise<void> {
    const row = profileRow(page, name).getByRole('cell');
    for (const [place, text] of cells.entries()) await expect(row.nth(place)).toHaveText(text);
  }

  const actionsOf = (page: Page, name: string): Locator =>
    page.getByRole('button', { name: `Actions for ${name}`, exact: true });

  /** Open the menu of `name`'s row, whose items are `items`, and choose `item`. */
  async function act(
    page: Page,
    name: string,
    items: readonly string[],
    item: string,
  ): Promise<void> {
    await actionsOf(page, name).click();
    await expect(page.getByRole('menuitem')).toHaveText(items);
    await page.getByRole('menuitem', { name: item, exact: true }).click();
  }

  const OWNER_ACTS = ['Edit…', 'Share…', 'Delete'];

  test('an administrator adds a profile, edits it, shares it by name and deletes it', async ({
    page,
    request,
  }) => {
    test.slow();
    const admin = await provisionAdminSession(request);
    const member = await createMemberSession(request, 'editor');
    const name = uniq('profile');
    const taken = await createProfile(request, admin, { idle_seconds: 1800 });
    await openTab(page, admin);
    await expect(page.getByRole('columnheader')).toHaveText([
      'Name',
      'Network',
      'CPU',
      'Memory',
      'Disk class',
      'Idle',
      'Visibility',
      'Actions',
    ]);

    await page.getByRole('button', { name: 'Add profile…' }).click();
    const adding = page.getByRole('dialog', { name: 'Add a sandbox profile' });
    const field = (label: string): Locator => adding.getByLabel(label, { exact: true });
    const create = adding.getByRole('button', { name: 'Create', exact: true });
    await expect(field('Name')).toHaveAccessibleDescription(
      'Letters, digits, _ and -, at most 64. It never changes.',
    );
    for (const label of ['CPU', 'Memory (MiB)', 'Disk class']) {
      await expect(field(label)).toHaveAttribute('placeholder', 'Provider default');
    }
    await expect(field('Disk class')).toHaveAccessibleDescription(
      "A class named on the provider's page.",
    );
    await expect(field('Idle (seconds)')).toHaveValue('1800');
    await expect(create).toBeDisabled();

    // A name out of the law, then one that is taken: the server's text stands under the field.
    await field('Name').fill('two words');
    await create.click();
    await expect(field('Name')).toHaveAccessibleDescription(
      /sandbox profile name two words must match/,
    );
    await field('Name').fill(taken);
    await create.click();
    await expect(field('Name')).toHaveAccessibleDescription(
      new RegExp(`sandbox profile ${taken} already exists`),
    );

    await field('Name').fill(name);
    await field('Description').fill('Short jobs');
    const network = adding.getByRole('combobox', { name: 'Network' });
    await expect(network).toHaveText("The most the person's reach allows");
    await network.click();
    await expect(page.getByRole('option')).toHaveText([
      "The most the person's reach allows",
      'none',
      'internal',
      'egress',
    ]);
    await page.getByRole('option', { name: 'internal', exact: true }).click();
    await field('Disk class').fill('fast-ssd');
    await field('Idle (seconds)').fill('900');

    // The provider here holds no CPU limit: its own words stand under the form, and nothing is saved.
    await field('CPU').fill('0.5');
    await create.click();
    await expect(
      adding
        .getByRole('alert')
        .filter({ hasText: 'this provider does not enforce the resource caps cpu' }),
    ).toBeVisible();
    const refused = await request.get(`${PROFILES_PATH}/${name}`, { headers: apiHeaders(admin) });
    expect(refused.status(), await refused.text()).toBe(404);
    await field('CPU').fill('');
    await create.click();
    await expect(adding).toBeHidden();
    made.unshift({ path: `${PROFILES_PATH}/${name}`, key: admin });
    await expectRow(page, name, ['internal', 'Default', 'Default', 'fast-ssd', '900 s', 'Private']);
    await expectRow(page, taken, [
      "Person's reach",
      'Default',
      'Default',
      'Default',
      '1800 s',
      'Private',
    ]);
    expect(await readProfile(request, admin, name)).toMatchObject({
      description: 'Short jobs',
      network: 'internal',
      cpu: null,
      memory_mb: null,
      disk_class: 'fast-ssd',
      idle_seconds: 900,
    });

    // The menu by keyboard: Escape leaves it with the focus back on its button.
    await actionsOf(page, name).press('Enter');
    await expect(page.getByRole('menuitem', { name: 'Edit…' })).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(actionsOf(page, name)).toBeFocused();

    await act(page, name, OWNER_ACTS, 'Edit…');
    const editing = page.getByRole('dialog', { name: `Edit ${name}` });
    await expect(editing.getByLabel('Name', { exact: true })).toHaveValue(name);
    await expect(editing.getByLabel('Name', { exact: true })).not.toBeEditable();
    await expect(editing.getByLabel('Description', { exact: true })).toHaveValue('Short jobs');
    await editing.getByLabel('Idle (seconds)', { exact: true }).fill('1200');
    await editing.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(editing).toBeHidden();
    await expect(page.getByRole('status').filter({ hasText: /^Saved\.$/ })).toBeVisible();
    await expectRow(page, name, ['internal', 'Default', 'Default', 'fast-ssd', '1200 s']);

    const memberId = await principalId(request, member);
    await act(page, name, OWNER_ACTS, 'Share…');
    const sharing = page.getByRole('dialog', { name: `Share ${name}` });
    await sharing.getByRole('radio', { name: 'Named people' }).click();
    await searchAndPick(
      page,
      sharing.getByRole('combobox', { name: 'Add a person' }),
      'Search people',
      memberId,
      `${await emailOf(request, member)} (${memberId})`,
    );
    await sharing.getByRole('button', { name: 'Share', exact: true }).click();
    await expect(sharing).toBeHidden();
    await expect(profileRow(page, name).getByRole('cell').nth(5)).toHaveText('Shared with 1');
    expect((await readProfile(request, member, name)).shared_with).toEqual([memberId]);

    // The deployment's own profile is no person's to share or delete.
    await actionsOf(page, 'default').click();
    await expect(page.getByRole('menuitem')).toHaveText(['Edit…']);
    await page.keyboard.press('Escape');

    await act(page, name, OWNER_ACTS, 'Delete');
    const confirm = page.getByRole('dialog', { name: `Delete ${name}?` });
    await expect(confirm).toContainText(
      'Agents, code tools, servers by command and published apps under this profile fail at their next open or start.',
    );
    await confirm.getByRole('button', { name: 'Delete', exact: true }).click();
    await expect(confirm).toBeHidden();
    await expect(profileRow(page, name)).toHaveCount(0);
    made = made.filter(({ path }) => path !== `${PROFILES_PATH}/${name}`);
    const gone = await request.get(`${PROFILES_PATH}/${name}`, { headers: apiHeaders(admin) });
    expect(gone.status(), await gone.text()).toBe(404);
  });

  test('another administrator is offered the edit alone of a profile shared with them', async ({
    page,
    request,
  }) => {
    const owner = await provisionAdminSession(request);
    const other = await provisionAdminSession(request);
    const name = await createProfile(request, owner, { idle_seconds: 600 }, [
      await principalId(request, other),
    ]);
    const unshared = await createProfile(request, owner, { idle_seconds: 600 });
    await openTab(page, other);
    await act(page, name, ['Edit…'], 'Edit…');
    const editing = page.getByRole('dialog', { name: `Edit ${name}` });
    await editing.getByLabel('Idle (seconds)', { exact: true }).fill('700');
    await editing.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(editing).toBeHidden();
    await expect(profileRow(page, name).getByRole('cell').nth(4)).toHaveText('700 s');
    await expect(profileRow(page, unshared)).toHaveCount(0);
  });

  for (const role of ['editor', 'viewer']) {
    test(`a member of the role ${role} reads the profiles shared with them and changes none`, async ({
      page,
      request,
    }) => {
      const admin = await provisionAdminSession(request);
      const member = await createMemberSession(request, role);
      const name = await createProfile(request, admin, { network: 'none', idle_seconds: 600 }, [
        await principalId(request, member),
      ]);
      const unshared = await createProfile(request, admin, { idle_seconds: 600 });
      await openTab(page, member);
      await expectRow(page, name, ['none', 'Default', 'Default', 'Default', '600 s']);
      await expect(profileRow(page, 'default')).toBeVisible();
      await expect(profileRow(page, unshared)).toHaveCount(0);
      await expect(
        page.getByText(
          'Adding a sandbox profile is outside your access — it needs an administrator.',
        ),
      ).toBeVisible();
      await expect(page.getByRole('button', { name: 'Add profile…' })).toHaveCount(0);
      await expect(page.getByRole('button', { name: /^Actions for / })).toHaveCount(0);
    });
  }

  for (const scheme of ['light', 'dark'] as const) {
    test.describe(`in the ${scheme} theme`, () => {
      test.use({ colorScheme: scheme });

      test('the tab says that its read failed, that it loads and that it holds nothing', async ({
        page,
      }) => {
        const reads = ({ pathname }: URL): boolean => pathname === PROFILES_PATH;
        await page.route(reads, (route) =>
          route.fulfill({ status: 500, json: { error: 'the store is down' } }),
        );
        await openTab(page, API_KEY);
        expect(
          await page.evaluate(() => document.documentElement.getAttribute('data-theme')),
        ).toBe(scheme);
        await expect(
          page.getByRole('alert').filter({ hasText: 'the store is down' }),
        ).toBeVisible();
        await page.unroute(reads);
        const release = await holdNext(page, PROFILES_PATH);
        await page.getByRole('button', { name: 'Retry', exact: true }).click();
        await expect(page.getByRole('tabpanel').locator('.tai-skeleton')).toBeVisible();
        release();
        await expect(profileRow(page, 'default')).toBeVisible();

        await page.route(reads, (route) => route.fulfill({ json: { data: { items: [] } } }));
        await openTab(page, API_KEY);
        await expect(page.getByText('No sandbox profiles', { exact: true })).toBeVisible();
        await expect(
          page.getByText('Add one to set the limits a sandbox runs with.'),
        ).toBeVisible();
      });
    });
  }

  test.describe('', { tag: needs('kind:versioning', 'setting:agent-kind:e2e-fake-kind') }, () => {
    test("an agent's sessions are opened from the profile its editor picks, and keep its limits", async ({
      page,
      request,
    }) => {
      test.slow();
      const admin = await provisionAdminSession(request);
      const profile = await createProfile(request, admin, {
        network: 'none',
        disk_class: 'fast-ssd',
        idle_seconds: 900,
      });
      const refused = await createProfile(request, admin, { idle_seconds: 600 });
      const agent = uniq('assistant').replace('_', '-');

      await seedCredential(page, admin);
      await page.goto('/agents?create=true');
      const sections = page
        .getByRole('navigation', { name: 'Agent sections' })
        .getByRole('link');
      await expect(sections.filter({ hasText: /^(Tools|Sandbox profile|Sessions)$/ })).toHaveText([
        'Tools',
        'Sandbox profile',
        'Sessions',
      ]);
      await page.getByRole('textbox', { name: 'Name', exact: true }).fill(agent);
      await page.getByRole('combobox', { name: 'Kind', exact: true }).click();
      await page.getByRole('option', { name: /^e2e-fake-kind\b/ }).click();
      await page.getByRole('textbox', { name: 'Agent file' }).fill('Answer in one line.');
      const picker = page
        .getByRole('region', { name: 'Sandbox profile' })
        .getByRole('combobox', { name: 'Sandbox profile' });
      await expect(picker).toHaveText('Deployment default');
      await expect(picker).toHaveAccessibleDescription(
        'Sessions from this agent run in a sandbox with these limits.',
      );
      await picker.click();
      await expect(page.getByRole('option').first()).toHaveText('Deployment default');
      await page
        .getByRole('option', {
          name: `${refused} — Person's reach · default cpu · default MiB · idle 600 s`,
          exact: true,
        })
        .click();

      // The profile picked is gone by the save, which says so under the select.
      const deleted = await request.delete(`${PROFILES_PATH}/${refused}`, {
        headers: apiHeaders(admin),
      });
      expect(deleted.status(), await deleted.text()).toBe(200);
      made = made.filter(({ path }) => path !== `${PROFILES_PATH}/${refused}`);
      const save = page.getByRole('button', { name: 'Save as v1' });
      await save.click();
      await expect(picker).toHaveAccessibleDescription(
        new RegExp(`sandbox_profile ${refused} is not yours or does not exist`),
      );
      await picker.click();
      await page
        .getByRole('option', {
          name: `${profile} — none · default cpu · default MiB · idle 900 s`,
          exact: true,
        })
        .click();
      await save.click();
      await expect(page.getByRole('heading', { level: 1, name: agent })).toBeVisible();
      made.unshift({ path: `/api/agents/${agent}`, key: admin });
      const saved = await request.get(`/api/agents/${agent}`, { headers: apiHeaders(admin) });
      expect(saved.status(), await saved.text()).toBe(200);
      expect(
        ((await saved.json()) as { data: { sandbox_profile: string | null } }).data.sandbox_profile,
      ).toBe(profile);

      const started = await request.post('/api/sessions', {
        headers: apiHeaders(admin),
        data: { agent },
      });
      expect(started.ok(), await started.text()).toBe(true);
      const { id } = ((await started.json()) as { data: { id: string } }).data;
      try {
        const edited = await request.put(`${PROFILES_PATH}/${profile}`, {
          headers: apiHeaders(admin),
          data: { idle_seconds: 1200 },
        });
        expect(edited.status(), await edited.text()).toBe(200);
        await page.goto(`/agents?tab=sessions&session=${id}`);
        const facts = page.locator('dt');
        await expect(
          facts
            .and(page.getByText('Sandbox profile', { exact: true }))
            .locator('xpath=following-sibling::dd[1]'),
        ).toHaveText(
          `${profile} — none · default cpu · default MiB · fast-ssd disk class · idle 900 s`,
        );
        for (const label of ['Network', 'Idle shutdown']) {
          await expect(facts.and(page.getByText(label, { exact: true }))).toHaveCount(0);
        }
      } finally {
        const closed = await request.post(`/api/sessions/${id}/close`, {
          headers: apiHeaders(admin),
          data: { force: true },
        });
        expect(closed.ok(), await closed.text()).toBe(true);
        // An agent with a session still closing is not deleted.
        await expect
          .poll(async () => {
            const read = await request.get(`/api/sessions/${id}`, { headers: apiHeaders(admin) });
            return ((await read.json()) as { data: { state: string } }).data.state;
          })
          .toBe('closed');
      }
    });
  });

  test.describe('', { tag: needs('kind:connectors', 'setting:sandbox') }, () => {
    test.beforeEach(async ({ request }) => {
      // The provider runs a server on its host: the image is a name, which it never pulls.
      await setDeploymentSettings(request, {
        CONNECTORS_COMMAND_IMAGE: `registry.e2e.test/command@sha256:${'0'.repeat(64)}`,
      });
    });

    test.afterEach(async ({ request }) => {
      await setDeploymentSettings(request, { CONNECTORS_COMMAND_IMAGE: '' });
    });

    test('a connector whose server runs in a sandbox picks its profile before its names', async ({
      page,
      request,
    }) => {
      const profile = await createProfile(request, API_KEY, { idle_seconds: 900 });
      await openConnectors(page, API_KEY);
      await page.getByRole('button', { name: 'Add custom connector' }).click();
      const dialog = page.getByRole('dialog', { name: 'Add custom connector' });
      await dialog.getByRole('radio', { name: 'MCP server by command' }).click();
      await dialog.getByRole('button', { name: 'Next', exact: true }).click();
      const picker = dialog.getByRole('combobox', { name: 'Sandbox profile' });
      await expect(picker).toHaveText('Deployment default');
      await expect(picker).toHaveAccessibleDescription(
        "Your tool's sandbox runs with these limits, whoever calls it.",
      );
      const labels = await dialog.locator('.tai-field-label').allInnerTexts();
      const place = labels.indexOf('Sandbox profile');
      expect(labels.indexOf('Command')).toBeLessThan(place);
      expect(labels[place + 1]).toBe('Display name');
      await picker.click();
      const option = `${profile} — Person's reach · default cpu · default MiB · idle 900 s`;
      await page.getByRole('option', { name: option, exact: true }).click();
      await expect(picker).toHaveText(option);
    });
  });
});
