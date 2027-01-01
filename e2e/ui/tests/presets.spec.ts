/**
 * Versioned presets over the REAL stack. The create dialog builds a preset over base
 * `e2e_echo` that is a LIVE tool (running it returns the baked payload), and authors the
 * input/output maps the detail then shows as body cards. Each write control on the detail
 * is gated on the caller's access: an editor session reaches every control on a preset it
 * owns, a viewer session reads a preset shared with it with the no-grant line in place of
 * "New version". A preset whose name a tool took shows why and is freed by its rename.
 */
import { type APIRequestContext, expect, type Locator, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import {
  API_KEY,
  apiHeaders,
  createMemberSession,
  fillFixedKwargs,
  postConfig,
  runTool,
  seedCredential,
  uniq,
  waitForReloadSettle,
} from './helpers';
import { pickTool } from './pickers';

test.describe('', { tag: needs('kind:versioning', 'probe-tools', 'mutable') }, () => {
  /**
   * Open the create dialog and fill the name, the description and the base tool `e2e_echo`,
   * returning the dialog for the caller's remaining fields.
   */
  async function openCreateDialog(page: Page, name: string): Promise<Locator> {
    await page.getByRole('button', { name: 'Create preset' }).click();
    const dialog = page.getByRole('dialog', { name: 'Create preset' });
    await dialog.getByRole('textbox', { name: 'Name' }).fill(name);
    // Description is REQUIRED and gates submit; the bound tool's LLM-facing docstring.
    await dialog.getByRole('textbox', { name: 'Description' }).fill(`echo preset ${name}`);
    const baseTool = dialog.getByRole('combobox', { name: 'Base tool', exact: true });
    await pickTool(page, baseTool, 'e2e_echo');
    await expect(baseTool).toHaveText('e2e_echo');
    return dialog;
  }

  /** A detail body card: the `section` headed by its `h3` title. */
  function bodyCard(page: Page, title: string): Locator {
    return page
      .locator('section')
      .filter({ has: page.getByRole('heading', { level: 3, name: title, exact: true }) });
  }

  /**
   * Create a preset over `e2e_echo` with two versions through the API as `key`'s principal,
   * its owner, so the detail has a version history whose non-current row offers a roll back.
   */
  async function createTwoVersionPreset(
    request: APIRequestContext,
    name: string,
    key: string = API_KEY,
  ): Promise<void> {
    const created = await request.post('/api/presets', {
      headers: apiHeaders(key),
      data: {
        name,
        base_tool: 'e2e_echo',
        description: `echo preset ${name}`,
        fixed_kwargs: { payload: uniq('p1') },
      },
    });
    expect(created.status(), await created.text()).toBe(200);
    const saved = await request.post(`/api/presets/${name}/versions`, {
      headers: apiHeaders(key),
      data: { fixed_kwargs: { payload: uniq('p2') } },
    });
    expect(saved.status(), await saved.text()).toBe(200);
  }

  /**
   * Open a preset's detail as the seeded session, returning once the caller's capability
   * projection (`GET /api/auth/me`) has answered and the version history is drawn, so a
   * write control's absence is read against a settled projection.
   */
  async function openPresetDetail(page: Page, name: string): Promise<void> {
    const projection = page.waitForResponse(
      (res) => new URL(res.url()).pathname === '/api/auth/me' && res.request().method() === 'GET',
    );
    await page.goto(`/presets?preset=${name}`);
    expect((await projection).status()).toBe(200);
    await expect(page.getByRole('heading', { level: 2, name })).toBeVisible();
    await expect(page.getByTestId('version-row-2')).toBeVisible();
  }

  test('create a preset over e2e_echo; UI detail + API list + live tool', async ({
    page,
    request,
  }) => {
    const name = uniq('preset');
    const payload = uniq('payload');

    await seedCredential(page);
    await page.goto('/presets');

    const dialog = await openCreateDialog(page, name);
    await fillFixedKwargs(dialog, { payload });
    await dialog.getByRole('button', { name: 'Create preset' }).click();

    // UI: the dialog closes onto the new preset's detail.
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('heading', { level: 2, name })).toBeVisible();

    // API: the presets list carries it.
    const list = await request.get('/api/presets', { headers: apiHeaders() });
    expect(list.status(), await list.text()).toBe(200);
    const listBody = (await list.json()) as { data: { name: string; active_version: number }[] };
    const row = listBody.data.find((r) => r.name === name);
    expect(row, `preset ${name} missing from /api/presets`).toBeTruthy();
    expect(row?.active_version).toBe(1);

    // The UI-created preset is a live tool: running it returns the baked payload.
    const result = await runTool(request, name, {});
    expect(result).toBe(payload);
  });

  test('author the input and output maps in the create dialog; the detail shows their cards', async ({
    page,
  }) => {
    const name = uniq('preset');
    const inputSchema = {
      type: 'object',
      properties: { text: { type: 'string' } },
      required: ['text'],
    };
    const inputMap = '{payload: .text}';
    const outputMap = '{echoed: .}';

    await seedCredential(page);
    await page.goto('/presets');

    // No fixed payload: the input map builds `payload` from the caller's `text`, which the
    // input schema (required by an input map) declares.
    const dialog = await openCreateDialog(page, name);
    await dialog.getByLabel('Input schema JSON').fill(JSON.stringify(inputSchema));
    await dialog.getByTestId('binding-jq-input-map').getByRole('textbox').first().fill(inputMap);
    // The input map is a jq expression: its visual-editor button opens the editor over the
    // typed program, and closing it unedited leaves the program as typed. The dialog's
    // accessible name is the editor's title, so finding it by name proves which editor opened.
    await dialog
      .getByRole('button', { name: 'Open the visual editor for Input map', exact: true })
      .click();
    const editor = page.getByRole('dialog', { name: 'Input map — Editor', exact: true });
    await expect(editor).toBeVisible();
    await editor.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(editor).toBeHidden();
    await expect(
      dialog.getByTestId('binding-jq-input-map').getByRole('textbox').first(),
    ).toHaveValue(inputMap);
    await dialog.getByTestId('binding-jq-output-map').getByRole('textbox').first().fill(outputMap);
    await dialog.getByRole('button', { name: 'Create preset' }).click();
    await expect(dialog).toBeHidden();

    // The dialog closes onto the new preset's detail.
    await expect(page.getByRole('heading', { level: 2, name })).toBeVisible();

    // The body cards show the authored schema and both programs.
    await expect(bodyCard(page, 'Input schema')).toContainText('text');
    await expect(bodyCard(page, 'Input map').locator('pre code')).toContainText(inputMap);
    await expect(bodyCard(page, 'Output map').locator('pre code')).toContainText(outputMap);
  });

  test('the base-tool picker narrows its tools to the search and picks the match', async ({
    page,
  }) => {
    await seedCredential(page);
    await page.goto('/presets');
    await page.getByRole('button', { name: 'Create preset' }).click();
    const dialog = page.getByRole('dialog', { name: 'Create preset' });
    const baseTool = dialog.getByRole('combobox', { name: 'Base tool', exact: true });
    await expect(baseTool).toBeEnabled();
    await baseTool.click();

    const search = page.getByRole('combobox', { name: 'Search tools', exact: true });
    const options = page.getByRole('listbox', { name: 'Base tool' }).getByRole('option');
    // A search no tool matches says so in place of the options.
    const nothing = uniq('no-such-tool');
    await search.fill(nothing);
    await expect(page.getByRole('status').filter({ hasText: 'Nothing matches' })).toHaveText(
      `Nothing matches “${nothing}”.`,
    );
    await expect(options).toHaveCount(0);

    // A search for words of the tool's declared description, which no tool name holds, finds
    // it too: every match is e2e_echo or a branch of it carrying its description.
    await search.fill('subject for extension');
    await expect(page.getByRole('option', { name: /^e2e_echo$/ })).toBeVisible();
    for (const label of await options.allTextContents()) expect(label).toContain('e2e_echo');

    // A search for the tool keeps only the options that contain it.
    await search.fill('e2e_echo');
    await expect(options.first()).toBeVisible();
    for (const label of await options.allTextContents()) expect(label).toContain('e2e_echo');
    await page.getByRole('option', { name: /^e2e_echo$/ }).click();
    await expect(search).toHaveCount(0);
    await expect(baseTool).toHaveText('e2e_echo');

    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(dialog).toBeHidden();
  });

  test.describe('a preset whose name a tool took', () => {
    /** The tool the fixture module `tai42_e2e_fixtures.fields_tool` binds; the stack boots without it. */
    const TAKEN = 'e2e_fields';
    const ENTRY = 'e2e-fields-late';
    const renamed = uniq('preset');

    test.afterEach(async ({ request }) => {
      await waitForReloadSettle(request);
      const removed = await request.delete(`/api/tools-config/entries/${ENTRY}`, {
        headers: apiHeaders(),
      });
      expect(removed.status(), await removed.text()).toBe(200);
      await waitForReloadSettle(request);
      const listed = await request.get('/api/presets', { headers: apiHeaders() });
      expect(listed.status(), await listed.text()).toBe(200);
      for (const { name } of ((await listed.json()) as { data: { name: string }[] }).data) {
        if (name !== TAKEN && name !== renamed) continue;
        const deleted = await request.delete(`/api/presets/${name}`, { headers: apiHeaders() });
        expect(deleted.status(), await deleted.text()).toBe(200);
      }
    });

    test('shows why, offers Rename before Delete alone, and is live again under its new name', async ({
      page,
      request,
    }) => {
      const payload = uniq('payload');
      const created = await request.post('/api/presets', {
        headers: apiHeaders(),
        data: {
          name: TAKEN,
          base_tool: 'e2e_echo',
          description: `echo preset ${TAKEN}`,
          fixed_kwargs: { payload },
        },
      });
      expect(created.status(), await created.text()).toBe(200);
      const added = await postConfig(request, '/api/tools-config/entries', {
        entries: [{ title: ENTRY, module: 'tai42_e2e_fixtures.fields_tool' }],
      });
      expect(added.status(), await added.text()).toBe(200);
      await waitForReloadSettle(request);

      await seedCredential(page);
      await page.goto(`/presets?preset=${TAKEN}`);
      const reason = page.getByRole('alert').filter({ hasText: `its name '${TAKEN}' is taken` });
      await expect(reason).toBeVisible();
      await expect(page.getByRole('button', { name: new RegExp(` preset ${TAKEN}$`) })).toHaveText([
        'Rename',
        'Delete',
      ]);
      await expect(page.getByRole('button', { name: 'New version' })).toHaveCount(0);

      await page.getByRole('button', { name: `Rename preset ${TAKEN}` }).click();
      const dialog = page.getByRole('dialog', { name: `Rename preset — ${TAKEN}` });
      await dialog.getByRole('textbox', { name: 'New name' }).fill(renamed);
      await dialog.getByRole('button', { name: 'Rename', exact: true }).click();
      await expect(dialog).toBeHidden();

      // The pane follows the record to its new name, where it is a live preset again.
      await expect(page.getByRole('heading', { level: 2, name: renamed })).toBeVisible();
      await expect(page.getByRole('button', { name: 'New version' })).toBeVisible();
      await expect(reason).toHaveCount(0);
      expect(await runTool(request, renamed, {})).toBe(payload);
      // The name it left stays the tool's.
      expect(await runTool(request, TAKEN, { text: 'kept' })).toBe('kept:3');
    });
  });

  const callerAccess = needs('kind:identity', 'kind:accounts', 'kind:tool_meta');
  test.describe(
    "the preset write controls follow the caller's access",
    { tag: callerAccess },
    () => {
      test('an editor reaches every write control with no read-only line', async ({
        page,
        request,
      }) => {
        const name = uniq('preset');
        // A preset is private to its owner, and its writes are the owner's alone.
        const editor = await createMemberSession(request, 'editor');
        await createTwoVersionPreset(request, name, editor);
        await seedCredential(page, editor);
        await openPresetDetail(page, name);

        await expect(page.getByRole('button', { name: 'New version' })).toBeVisible();
        await expect(page.getByRole('button', { name: `Edit details for ${name}` })).toBeVisible();
        await expect(page.getByRole('button', { name: `Rename preset ${name}` })).toBeVisible();
        await expect(page.getByRole('button', { name: `Delete preset ${name}` })).toBeVisible();
        // Every history row carries its roll back; the current version's is disabled.
        await expect(page.getByRole('button', { name: 'Roll back to version 1' })).toBeEnabled();
        await expect(page.getByRole('button', { name: 'Roll back to version 2' })).toBeDisabled();
        await expect(
          page.getByRole('status').filter({ hasText: 'is outside your access' }),
        ).toHaveCount(0);
      });

      test('a viewer reads the preset with the no-grant line and no write control', async ({
        page,
        request,
      }) => {
        const name = uniq('preset');
        // A preset is private until its owner shares it, and only a signed-in member shares with everyone.
        const owner = await createMemberSession(request, 'editor');
        await createTwoVersionPreset(request, name, owner);
        const shared = await request.post(`/api/presets/${name}/share`, {
          headers: apiHeaders(owner),
          data: { with: '*' },
        });
        expect(shared.status(), await shared.text()).toBe(200);
        await seedCredential(page, await createMemberSession(request, 'viewer'));
        await openPresetDetail(page, name);

        await expect(
          page.getByRole('status').filter({ hasText: 'Saving a new version' }),
        ).toHaveText(
          'Saving a new version is outside your access — this preset is shown read-only.',
        );
        await expect(page.getByRole('button', { name: 'New version' })).toHaveCount(0);
        await expect(page.getByRole('button', { name: `Edit details for ${name}` })).toHaveCount(0);
        await expect(page.getByRole('button', { name: `Rename preset ${name}` })).toHaveCount(0);
        await expect(page.getByRole('button', { name: `Delete preset ${name}` })).toHaveCount(0);
        await expect(page.getByRole('button', { name: /^Roll back to version / })).toHaveCount(0);
      });
    },
  );
});
