/**
 * The Variables page over the real stack: a member adds, replaces, shares and deletes the variables
 * they own from its table, in both themes. A secret's value is typed and never shown again; one an
 * administrator moved holds no value until its new owner enters one. A sharee and a viewer read the
 * table and are offered no act on what is not theirs.
 */
import { type APIRequestContext, expect, type Locator, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import {
  API_KEY,
  apiHeaders,
  createMemberSession,
  holdNext,
  principalId,
  seedCredential,
  uniq,
} from './helpers';

const declared = needs('kind:connectors', 'kind:identity', 'kind:accounts', 'mutable');

const NAME_HELP =
  'Upper-case letters, digits and underscores, a letter first: API_KEY. It never changes.';
const SECRET_HELP = 'Encrypted. Never shown again — not to you.';
const EMPTY = 'No variables yet. A variable is a value your code tools read by name.';
const MASK = '••••••';
const LINES = 'first line\n  second line\nlast line';

interface VariableView {
  readonly value: string | null;
  readonly secret: boolean;
  readonly has_value: boolean;
  readonly owner_display_name: string;
}

test.describe('', { tag: declared }, () => {
  /** The variables a test leaves and the session of each one's owner. */
  let made: { readonly name: string; readonly key: string }[] = [];

  test.afterEach(async ({ request }) => {
    const ending = made;
    made = [];
    for (const { name, key } of ending) await deleteVariable(request, key, name);
  });

  const variableName = (): string => uniq('var').toUpperCase();

  async function deleteVariable(
    request: APIRequestContext,
    key: string,
    name: string,
  ): Promise<void> {
    const deleted = await request.delete(`/api/variables/${name}`, { headers: apiHeaders(key) });
    expect(deleted.status(), await deleted.text()).toBe(200);
  }

  /** Make a variable of `key`'s own; its name. */
  async function createVariable(
    request: APIRequestContext,
    key: string,
    value: string,
    secret = false,
  ): Promise<string> {
    const name = variableName();
    const created = await request.post('/api/variables', {
      headers: apiHeaders(key),
      data: { name, value, secret },
    });
    expect(created.status(), await created.text()).toBe(200);
    return name;
  }

  async function readVariable(
    request: APIRequestContext,
    key: string,
    name: string,
  ): Promise<VariableView> {
    const read = await request.get(`/api/variables/${name}`, { headers: apiHeaders(key) });
    expect(read.status(), await read.text()).toBe(200);
    return ((await read.json()) as { data: VariableView }).data;
  }

  async function shareVariable(
    request: APIRequestContext,
    key: string,
    name: string,
    sharees: readonly string[],
  ): Promise<void> {
    const shared = await request.post(`/api/variables/${name}/share`, {
      headers: apiHeaders(key),
      data: { with: await Promise.all(sharees.map((sharee) => principalId(request, sharee))) },
    });
    expect(shared.status(), await shared.text()).toBe(200);
  }

  /** The administrator's `act` on the variable `name`; a transfer is to the administrator. */
  async function administratorActs(
    request: APIRequestContext,
    name: string,
    act: 'disable' | 'transfer',
  ): Promise<void> {
    const acted = await request.post(`/api/ownership/team-things/variables/${name}/${act}`, {
      headers: apiHeaders(API_KEY),
      ...(act === 'transfer' ? { data: {} } : {}),
    });
    expect(acted.status(), await acted.text()).toBe(200);
  }

  /** Open the page as the holder of `key`. */
  async function openVariables(page: Page, key: string): Promise<void> {
    await seedCredential(page, key);
    await page.goto('/variables');
    await expect(page.getByRole('heading', { name: 'Variables', level: 1 })).toBeVisible();
  }

  const variableRows = (page: Page): Locator =>
    page.getByRole('row').filter({ has: page.getByRole('cell') });

  const variableRow = (page: Page, name: string): Locator =>
    variableRows(page).filter({ has: page.getByText(name, { exact: true }) });

  const actionsFor = (page: Page, name: string): Locator =>
    page.getByRole('button', { name: `Actions for ${name}`, exact: true });

  /** The page's own button; an empty list repeats it. */
  const addButton = (page: Page): Locator =>
    page.getByRole('button', { name: 'Add variable…', exact: true }).first();

  /** Pick `item` in the menu of `name`; the dialog it opens. */
  async function pickAct(page: Page, name: string, item: string): Promise<Locator> {
    await actionsFor(page, name).click();
    await page.getByRole('menuitem', { name: item, exact: true }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    return dialog;
  }

  const field = (dialog: Locator, name: 'Name' | 'Value'): Locator =>
    dialog.getByRole('textbox', { name, exact: true });

  const press = (dialog: Locator, name: string): Promise<void> =>
    dialog.getByRole('button', { name, exact: true }).click();

  for (const scheme of ['light', 'dark'] as const) {
    test.describe(`in the ${scheme} theme`, () => {
      test.use({ colorScheme: scheme });

      test('a member adds, replaces and deletes a plain and a secret variable', async ({
        page,
        request,
      }) => {
        const member = await createMemberSession(request, 'editor');
        const [plain, secret] = [variableName(), variableName()];
        const [first, second] = [uniq('first'), uniq('second')];

        await openVariables(page, member);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await expect(page.getByText(EMPTY)).toBeVisible();
        await expect(
          page.getByRole('main').getByText('Capabilities', { exact: true }),
        ).toBeVisible();

        await addButton(page).click();
        const dialog = page.getByRole('dialog');
        await expect(dialog.getByText(NAME_HELP)).toBeVisible();
        await expect(dialog.getByText(SECRET_HELP)).toBeVisible();
        await expect(dialog.getByRole('checkbox', { name: 'Secret' })).not.toBeChecked();
        await field(dialog, 'Name').fill(plain);
        await field(dialog, 'Value').fill(LINES);
        await press(dialog, 'Create');
        await expect(dialog).toBeHidden();
        made.push({ name: plain, key: member });
        await expect(variableRow(page, plain)).toContainText('second line');
        expect((await readVariable(request, member, plain)).value).toBe(LINES);

        await addButton(page).click();
        await field(dialog, 'Name').fill(secret);
        await dialog.getByRole('checkbox', { name: 'Secret' }).check();
        await field(dialog, 'Value').fill(first);
        await expect(field(dialog, 'Value')).toHaveValue(first);
        await press(dialog, 'Create');
        await expect(dialog).toBeHidden();
        const secretRow = variableRow(page, secret);
        await expect(secretRow.getByText(MASK, { exact: true })).toBeVisible();
        await expect(secretRow.getByText('Secret', { exact: true })).toBeVisible();
        await expect(page.getByText(first)).toHaveCount(0);

        for (const column of ['Name', 'Value', 'Owner']) {
          await expect(page.getByRole('columnheader', { name: column, exact: true })).toBeVisible();
        }
        for (const name of [plain, secret]) {
          const row = variableRow(page, name);
          await expect(row.getByText('You', { exact: true })).toBeVisible();
          await expect(row.getByText('Private', { exact: true })).toBeVisible();
          await expect(row.getByRole('button', { name: /^Copy/ })).toBeVisible();
        }

        await pickAct(page, plain, 'Edit…');
        await expect(field(dialog, 'Name')).toHaveValue(plain);
        await expect(field(dialog, 'Name')).not.toBeEditable();
        await expect(dialog.getByRole('checkbox', { name: 'Secret' })).toBeDisabled();
        await expect(field(dialog, 'Value')).toHaveValue(LINES);
        await field(dialog, 'Value').fill('replaced');
        await press(dialog, 'Save');
        await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
        await expect(variableRow(page, plain).getByText('replaced', { exact: true })).toBeVisible();

        await page.reload();
        await pickAct(page, secret, 'Edit…');
        await expect(dialog.getByRole('checkbox', { name: 'Secret' })).toBeChecked();
        await expect(field(dialog, 'Value')).toHaveCount(0);
        await press(dialog, 'Replace…');
        await expect(field(dialog, 'Value')).toHaveValue('');
        await field(dialog, 'Value').fill(second);
        await press(dialog, 'Save');
        await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
        await expect(secretRow.getByText(MASK, { exact: true })).toBeVisible();
        await expect(page.getByText(second)).toHaveCount(0);

        await page.reload();
        await pickAct(page, secret, 'Delete');
        await expect(
          dialog.getByText(`Code tools that read ${secret} fail at their next call.`),
        ).toBeVisible();
        await dialog.getByRole('button', { name: /^Delete/ }).click();
        await expect(dialog).toBeHidden();
        await expect(secretRow).toHaveCount(0);
        await expect(variableRow(page, plain)).toBeVisible();
      });

      test('a secret moved to another owner holds no value until they enter one', async ({
        page,
        request,
      }) => {
        const member = await createMemberSession(request, 'editor');
        const name = await createVariable(request, member, uniq('sealed'), true);
        await administratorActs(request, name, 'transfer');
        made.push({ name, key: API_KEY });

        await openVariables(page, API_KEY);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        const row = variableRow(page, name);
        await expect(row.getByText('No value', { exact: true })).toBeVisible();
        await expect(row.getByText(MASK, { exact: true })).toHaveCount(0);
        const dialog = await pickAct(page, name, 'Edit…');
        await expect(dialog.getByRole('button', { name: 'Replace…', exact: true })).toHaveCount(0);
        await press(dialog, 'Enter value…');
        const entered = uniq('entered');
        await field(dialog, 'Value').fill(entered);
        await press(dialog, 'Save');
        await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
        await expect(row.getByText(MASK, { exact: true })).toBeVisible();
        await expect(row.getByText('No value', { exact: true })).toHaveCount(0);
        await expect(page.getByText(entered)).toHaveCount(0);
        expect(await readVariable(request, API_KEY, name)).toMatchObject({
          secret: true,
          value: null,
          has_value: true,
        });
      });

      test('the page stands after Media formats, says that it loads, and reads again after a failure', async ({
        page,
        request,
      }) => {
        const member = await createMemberSession(request, 'editor');
        const name = await createVariable(request, member, 'north');
        made.push({ name, key: member });
        const reads = ({ pathname }: URL): boolean => pathname === '/api/variables';
        await page.route(reads, (route) =>
          route.fulfill({ status: 500, json: { error: 'the store is down' } }),
        );

        await openVariables(page, member);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await expect(
          page.getByRole('alert').filter({ hasText: 'the store is down' }),
        ).toBeVisible();
        await expect(page.getByText(EMPTY)).toHaveCount(0);
        await page.unroute(reads);
        const release = await holdNext(page, '/api/variables');
        await page.getByRole('button', { name: 'Retry', exact: true }).click();
        await expect(page.getByRole('main').locator('.tai-skeleton').first()).toBeVisible();
        release();
        await expect(variableRow(page, name).getByText('north', { exact: true })).toBeVisible();

        const links = await page
          .getByRole('navigation', { name: 'Primary' })
          .getByRole('list', { name: 'Capabilities' })
          .getByRole('link')
          .allInnerTexts();
        const presets = links.indexOf('Presets');
        expect(links.slice(presets, presets + 3)).toEqual([
          'Presets',
          'Media formats',
          'Variables',
        ]);
      });

      test('a refused act says the server’s text in its dialog, and a closed one gives the focus back', async ({
        page,
        request,
      }) => {
        const member = await createMemberSession(request, 'editor');
        const name = await createVariable(request, member, 'north');

        await openVariables(page, member);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await addButton(page).focus();
        await page.keyboard.press('Enter');
        const dialog = page.getByRole('dialog');
        await field(dialog, 'Name').fill('api_key');
        await field(dialog, 'Value').fill('typed');
        await press(dialog, 'Create');
        await expect(dialog.getByText(/variable name api_key must match/)).toBeVisible();
        await field(dialog, 'Name').fill(name);
        await press(dialog, 'Create');
        await expect(dialog.getByText(`variable ${name} already exists`)).toBeVisible();
        await expect(field(dialog, 'Value')).toHaveValue('typed');
        await page.keyboard.press('Escape');
        await expect(dialog).toBeHidden();
        await expect(addButton(page)).toBeFocused();

        await pickAct(page, name, 'Edit…');
        await page.keyboard.press('Escape');
        await expect(dialog).toBeHidden();
        await expect(actionsFor(page, name)).toBeFocused();

        // The variable is gone by the time its owner confirms.
        await pickAct(page, name, 'Delete');
        await deleteVariable(request, member, name);
        await dialog.getByRole('button', { name: /^Delete/ }).click();
        await expect(
          dialog.getByText(`variable ${name} is not yours or does not exist`),
        ).toBeVisible();
      });

      test('its owner shares a variable from its row, and is told that it is disabled', async ({
        page,
        request,
      }) => {
        const owner = await createMemberSession(request, 'editor');
        const named = await createMemberSession(request, 'editor');
        const name = await createVariable(request, owner, 'north');
        made.push({ name, key: owner });

        await openVariables(page, owner);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        const row = variableRow(page, name);
        await pickAct(page, name, 'Share…');
        const dialog = page.getByRole('dialog', { name: `Share ${name}` });
        await dialog.getByRole('radio', { name: 'Named people' }).click();
        // Only an administrator lists people, so a member types the person's id.
        await dialog
          .getByLabel('Person id', { exact: true })
          .fill(await principalId(request, named));
        await press(dialog, 'Add person');
        await press(dialog, 'Share');
        await expect(dialog).toBeHidden();
        await expect(row.getByText(/^Shared/)).toBeVisible();
        expect((await readVariable(request, named, name)).value).toBe('north');

        await pickAct(page, name, 'Share…');
        await press(dialog, 'Unshare');
        await expect(dialog).toBeHidden();
        await expect(row.getByText('Private', { exact: true })).toBeVisible();

        await administratorActs(request, name, 'disable');
        await page.reload();
        await expect(row.getByText('Disabled', { exact: true })).toBeVisible();
      });

      for (const role of ['editor', 'viewer'] as const) {
        test(`a sharee who is ${role} reads the table and is offered no act on it`, async ({
          page,
          request,
        }) => {
          const owner = await createMemberSession(request, 'editor');
          const sharee = await createMemberSession(request, role);
          const plain = await createVariable(request, owner, 'north');
          const secret = await createVariable(request, owner, uniq('sealed'), true);
          made.push({ name: plain, key: owner }, { name: secret, key: owner });
          await openVariables(page, sharee);
          await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
          await expect(page.getByText(EMPTY)).toBeVisible();

          for (const name of [plain, secret]) await shareVariable(request, owner, name, [sharee]);
          const ownerName = (await readVariable(request, sharee, plain)).owner_display_name;
          await page.reload();

          await expect(variableRows(page)).toHaveCount(2);
          await expect(variableRow(page, plain).getByText('north', { exact: true })).toBeVisible();
          await expect(variableRow(page, secret).getByText(MASK, { exact: true })).toBeVisible();
          for (const name of [plain, secret]) {
            await expect(
              variableRow(page, name).getByText(ownerName, { exact: true }),
            ).toBeVisible();
            await expect(actionsFor(page, name)).toHaveCount(0);
          }
          const add = page.getByRole('button', { name: 'Add variable…', exact: true });
          await expect(add).toHaveCount(role === 'viewer' ? 0 : 1);
        });
      }
    });
  }
});
