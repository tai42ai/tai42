/**
 * The presets "polish" surfaces over the REAL versioning store: the rename
 * referee preflight, the version-history compare, per-version tag editing, the
 * dry-run validate verdict, and the absence of the conflicted section when no
 * preset is quarantined. Every effect is driven through the live Studio and the
 * real skeleton doors it calls.
 */
import { expect, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { apiHeaders, fillFixedKwargs, seedCredential, uniq } from './helpers';
import { pickTool } from './pickers';

const declared = needs(
  'kind:versioning',
  'probe-tools',
  'mutable',
  'setting:no-quarantined-presets',
);

test.describe('', { tag: declared }, () => {
  /** Create a preset over `e2e_echo` baking `payload`, landing on its detail view. */
  async function createEchoPreset(page: Page, name: string, payload: string): Promise<void> {
    await page.goto('/presets');
    await page.getByRole('button', { name: 'Create preset' }).click();
    const dialog = page.getByRole('dialog', { name: 'Create preset' });
    await dialog.getByRole('textbox', { name: 'Name' }).fill(name);
    // Description is REQUIRED and gates submit; the bound tool's LLM-facing docstring.
    await dialog.getByRole('textbox', { name: 'Description' }).fill(`echo preset ${name}`);
    const baseTool = dialog.getByRole('combobox', { name: 'Base tool', exact: true });
    await pickTool(page, baseTool, 'e2e_echo');
    await expect(baseTool).toHaveText('e2e_echo');
    await fillFixedKwargs(dialog, { payload });
    await dialog.getByRole('button', { name: 'Create preset' }).click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('heading', { level: 2, name })).toBeVisible();
  }

  test('rename preflight lists holders and disables submit', async ({ page, request }) => {
    const base = uniq('base');
    const composer = uniq('composer');
    await seedCredential(page);
    await createEchoPreset(page, base, uniq('payload'));

    // Seed the referee: a preset over `e2e_bind_refusal_probe` whose composed call names
    // `base`. The referee is only the fixture the rename PREFLIGHT is about, so it is
    // created through the presets create door — a deterministic setup.
    const created = await request.post('/api/presets', {
      headers: apiHeaders(),
      data: {
        name: composer,
        base_tool: 'e2e_bind_refusal_probe',
        description: 'probe preset composing the base preset',
        fixed_kwargs: { tool: base, tool_kwargs: {} },
      },
    });
    expect(created.status(), await created.text()).toBe(200);

    // Renaming the referenced preset is preflighted: the holder list names the referee
    // and the submit button is disabled.
    await page.goto(`/presets?preset=${base}`);
    await page.getByRole('button', { name: `Rename preset ${base}` }).click();
    const renameDialog = page.getByRole('dialog', { name: `Rename preset — ${base}` });
    await expect(renameDialog).toBeVisible();
    await expect(renameDialog.getByText('Still used by — update these first:')).toBeVisible();
    await expect(renameDialog.getByRole('list', { name: `Holders of ${base}` })).toContainText(
      composer,
    );
    await expect(renameDialog.getByRole('button', { name: 'Rename' })).toBeDisabled();
  });

  test('version history compare shows the changed path row and per-version tags', async ({
    page,
  }) => {
    const name = uniq('preset');
    await seedCredential(page);
    await createEchoPreset(page, name, uniq('p1'));
    await page.goto(`/presets?preset=${name}`);

    // Save two new versions, each changing the baked payload.
    for (const payload of [uniq('p2'), uniq('p3')]) {
      await page.getByRole('button', { name: 'New version' }).click();
      const saveDialog = page.getByRole('dialog', { name: `Save version — ${name}` });
      await fillFixedKwargs(saveDialog, { payload });
      await saveDialog.getByRole('button', { name: 'Save as new version' }).click();
      await expect(saveDialog).toBeHidden();
    }

    // Compare v1 → v2: the two-click arm opens the diff, which lists the changed
    // baked-payload path as its own row.
    await page.getByRole('button', { name: 'Compare version 1' }).click();
    await page.getByRole('button', { name: 'Compare version 2' }).click();
    const compareDialog = page.getByRole('dialog', { name: 'v1 compared with v2' });
    await expect(compareDialog).toBeVisible();
    await expect(compareDialog.getByTestId('diff-row-fixed_kwargs.payload')).toBeVisible();
    await compareDialog.getByRole('button', { name: 'Close' }).click();

    // Edit version 2's tags: the chip appears in that version's history row.
    const tag = uniq('tag');
    await page.getByRole('button', { name: 'Edit tags for version 2' }).click();
    const tagsDialog = page.getByRole('dialog', { name: 'Edit tags — version 2' });
    await tagsDialog.getByRole('textbox', { name: 'Tags' }).fill(tag);
    await tagsDialog.getByRole('textbox', { name: 'Tags' }).press('Enter');
    await tagsDialog.getByRole('button', { name: 'Save tags' }).click();
    await expect(page.getByTestId('version-row-2').getByText(tag)).toBeVisible();
  });

  test('the presets edit-details dialog writes the overlay display name + tags', async ({
    page,
    request,
  }) => {
    const name = uniq('preset');
    await seedCredential(page);
    await createEchoPreset(page, name, uniq('payload'));

    // The presets screen edits the tool_meta overlay's display name, tags and folder;
    // hiding a tool and its badges are edited on the tools screen.
    await page.goto(`/presets?preset=${name}`);
    await page.getByRole('button', { name: `Edit details for ${name}` }).click();
    const dialog = page.getByRole('dialog', { name: `Edit details — ${name}` });
    await expect(dialog).toBeVisible();
    const displayName = uniq('Nice name');
    const tag = uniq('team');
    await dialog.getByLabel('Display name').fill(displayName);
    await dialog.getByRole('textbox', { name: 'Tags' }).fill(tag);
    await dialog.getByRole('textbox', { name: 'Tags' }).press('Enter');
    await dialog.getByRole('button', { name: 'Save details' }).click();
    await expect(dialog).toBeHidden();

    // Read the overlay back through the API twin: the merge-patch wrote both fields.
    await expect
      .poll(async () => {
        const meta = (await (
          await request.get('/api/tool-meta', { headers: apiHeaders() })
        ).json()) as {
          data: { meta: { tool_name: string; display_name: string | null; tags: string[] }[] };
        };
        const row = meta.data.meta.find((r) => r.tool_name === name);
        return row ? { display_name: row.display_name, hasTag: row.tags.includes(tag) } : null;
      })
      .toEqual({ display_name: displayName, hasTag: true });
  });

  test('validate reports a clean bind, and no conflicted section when none is quarantined', async ({
    page,
  }) => {
    await seedCredential(page);

    // The list-level conflicted section is absent while every preset is healthy.
    await page.goto('/presets');
    await expect(page.getByTestId('presets-conflicted-section')).toHaveCount(0);

    // The Validate button on a valid create draft returns the clean-bind verdict.
    await page.getByRole('button', { name: 'Create preset' }).click();
    const dialog = page.getByRole('dialog', { name: 'Create preset' });
    await dialog.getByRole('textbox', { name: 'Name' }).fill(uniq('draft'));
    // Description is REQUIRED: the validate door mirrors the create rule and
    // rejects an empty one, so the draft must carry it to bind cleanly.
    await dialog.getByRole('textbox', { name: 'Description' }).fill('a draft that binds cleanly');
    const baseTool = dialog.getByRole('combobox', { name: 'Base tool', exact: true });
    await pickTool(page, baseTool, 'e2e_echo');
    await expect(baseTool).toHaveText('e2e_echo');
    await fillFixedKwargs(dialog, { payload: 'x' });
    await dialog.getByRole('button', { name: 'Validate' }).click();
    await expect(dialog.getByText('Draft binds cleanly')).toBeVisible();
  });
});
