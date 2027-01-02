/**
 * The Studio TOOLS screen tool_meta surface, driven over the real
 * multi-worker stack and DOUBLE-ASSERTED through the same-origin tool-meta API the
 * app itself uses. The screen merges each tool's native tags (`/api/tools/tags`)
 * with its overlay row (`/api/tool-meta`): a display name over the real name, a flat
 * file-explorer list (breadcrumb + subfolders) with a tag-chip OR filter, and the full
 * five-field edit dialog (display name, tags, badges, folder, visibility). An
 * effectively hidden tool is excluded outright — unhiding is a CLI/API operation
 * (overlay `hidden:false`), never a screen toggle.
 *
 * The list paginates client-side (24 entries per page by default) over a catalog larger
 * than one page, and the shell-owned `?tags=` and `?q=` deep links filter the whole
 * current directory BEFORE the page slice — so every navigation here scopes the list
 * with them, keeping each asserted tool inside a single page whatever else bears its tag.
 *
 * Every fixture is SEEDED through the API and, where the UI mutates state (the edit
 * dialog), the effect is read back through the API — so a green assertion proves the
 * served bundle drove the real overlay store, not a client-only illusion. The overlay
 * is DB-backed and this stack is shared/serial, so each test cleans up the rows and
 * folders it created.
 *
 * The edit control is gated on the caller's access to the overlay write route: an editor
 * session reaches "Edit" on every tool row and its save lands in the overlay store.
 */
import { type APIRequestContext, expect, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { apiHeaders, createMemberSession, seedCredential, uniq } from './helpers';

const declared = needs('kind:tool_meta', 'probe-tools', 'mutable', 'setting:tool:generate_uuid');

test.describe('', { tag: declared }, () => {
  /** The tools whose overlay a test may touch; reset before and after so a shared,
   *  serial stack never leaks organizational state between specs. */
  const TOUCHED_TOOLS = ['e2e_echo', 'generate_uuid'];

  async function resetOverlay(request: APIRequestContext): Promise<void> {
    for (const name of TOUCHED_TOOLS) {
      await request.delete(`/api/tool-meta/tools/${name}`, { headers: apiHeaders() });
    }
    // Drop every folder — leaves are safe to delete, and the tree is shallow here.
    const meta = (await (
      await request.get('/api/tool-meta', { headers: apiHeaders() })
    ).json()) as {
      data: { folders: { id: string; parent_id: string | null }[] };
    };
    // Delete deepest-first so a parent is never blocked by a child: a >=2-level
    // nested folder must lose its leaf before its parent, or the parent delete 409s.
    // A root-vs-nonroot split only orders one level, so walk each folder's parent
    // chain for its true depth and sort by that.
    const parentOf = new Map(meta.data.folders.map((f) => [f.id, f.parent_id]));
    const depthOf = (folder: { id: string; parent_id: string | null }): number => {
      let depth = 0;
      let cursor = folder.parent_id;
      // Bounded by the folder count — a cycle can never be created (the API rejects
      // it), so the chain always terminates at a root.
      while (cursor !== null) {
        depth += 1;
        cursor = parentOf.get(cursor) ?? null;
      }
      return depth;
    };
    const byDepth = [...meta.data.folders].sort((a, b) => depthOf(b) - depthOf(a));
    for (const folder of byDepth) {
      await request.delete(`/api/tool-meta/folders/${folder.id}`, { headers: apiHeaders() });
    }
  }

  async function upsert(
    request: APIRequestContext,
    tool: string,
    patch: Record<string, unknown>,
  ): Promise<void> {
    const res = await request.patch(`/api/tool-meta/tools/${tool}`, {
      headers: apiHeaders(),
      data: patch,
    });
    expect(res.status(), await res.text()).toBe(200);
  }

  async function createFolder(request: APIRequestContext, name: string): Promise<string> {
    const res = await request.post('/api/tool-meta/folders', {
      headers: apiHeaders(),
      data: { name },
    });
    expect(res.status(), await res.text()).toBe(200);
    return ((await res.json()) as { data: { id: string } }).data.id;
  }

  /** Navigate to a scoped tools URL and wait for GET responses on `/api/tools/tags` and
   *  `/api/tool-meta`. While those reads are pending every tool lacks tags and overlay
   *  state, so an absence assertion could hold for the wrong reason — navigations that
   *  assert absence go through here. The waits resolve on the wire (the shell issues a
   *  second `/api/tool-meta` read, so that leg may resolve on either); the gap to the
   *  committed merge is covered by each call site's rendered anchor. */
  async function gotoToolsSettled(page: Page, url: string): Promise<void> {
    const sideReads = ['/api/tools/tags', '/api/tool-meta'].map((path) =>
      page.waitForResponse(
        (response) =>
          response.url().includes(path) && response.request().method() === 'GET' && response.ok(),
      ),
    );
    await page.goto(url);
    await Promise.all(sideReads);
  }

  test.beforeEach(async ({ request }) => {
    await resetOverlay(request);
  });
  test.afterEach(async ({ request }) => {
    await resetOverlay(request);
  });

  test('display name + merged native/overlay tags render; edit dialog round-trips through the API', async ({
    page,
    request,
  }) => {
    const displayName = uniq('Echo');
    const overlayTag = uniq('team');
    await upsert(request, 'e2e_echo', { display_name: displayName, tags: [overlayTag] });

    await seedCredential(page);
    // Many tools bear `e2e`; the name filter narrows the scoped list to the tool under test.
    await page.goto('/tools?tags=e2e&q=e2e_echo');

    // The tool renders its display name; its real name stays visible for identity. The
    // flat explorer lists each tool once and the link's spoken name, which holds both names, is
    // exact, so no group scoping is needed to disambiguate substring or per-group-duplicate
    // matches.
    const linkName = `Open tool ${displayName} e2e_echo`;
    const link = page.getByRole('link', { name: linkName, exact: true });
    await expect(link).toBeVisible();
    await expect(link).toContainText(displayName);
    await expect(link).toContainText('e2e_echo');

    // MERGED tags: e2e_echo carries BOTH its native `e2e` tag and its overlay tag, and the
    // tag-chip OR filter keeps the tool under either — so both are on its merged set. The
    // native leg is the filter already applied above; a selected tag is always surfaced as
    // a PRESSED chip regardless of the visible-chip cap (which collapses the rest into a
    // static "+N more"), so the pressed chip proves the filter UI reflects it.
    await expect(
      page
        .getByRole('group', { name: 'Filter tools by tag' })
        .getByRole('button', { name: /^e2e \(/ }),
    ).toHaveAttribute('aria-pressed', 'true');

    // The overlay leg — filtering by the overlay tag keeps the tool and its chip is pressed,
    // proving the overlay tag merged onto the native set.
    await page.goto(`/tools?tags=${overlayTag}`);
    const overlayChip = page
      .getByRole('group', { name: 'Filter tools by tag' })
      .getByRole('button', { name: new RegExp(`^${overlayTag} \\(`) });
    await expect(overlayChip).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByRole('link', { name: linkName, exact: true })).toBeVisible();

    // Edit dialog round-trip: change the display name through the UI, read it back via API.
    await page.getByRole('button', { name: `Edit tool e2e_echo`, exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit e2e_echo' });
    await expect(dialog).toBeVisible();
    const renamed = uniq('Renamed');
    const nameField = dialog.getByLabel('Display name');
    await nameField.fill(renamed);
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(dialog).toBeHidden();

    await expect
      .poll(async () => {
        const meta = (await (
          await request.get('/api/tool-meta', { headers: apiHeaders() })
        ).json()) as {
          data: { meta: { tool_name: string; display_name: string | null }[] };
        };
        return meta.data.meta.find((row) => row.tool_name === 'e2e_echo')?.display_name ?? null;
      })
      .toBe(renamed);
  });

  test('the edit dialog opens on the stored display name, tags, badges, folder and visibility', async ({
    page,
    request,
  }) => {
    const displayName = uniq('Echo');
    const tag = uniq('team');
    const badge = uniq('beta');
    const folderName = uniq('Probes');
    const folderId = await createFolder(request, folderName);
    await upsert(request, 'e2e_echo', {
      display_name: displayName,
      tags: [tag],
      badges: [badge],
      folder_id: folderId,
      hidden: false,
    });

    await seedCredential(page);
    // The filed tool is listed inside its folder; the name filter keeps it on one page.
    await gotoToolsSettled(page, '/tools?tags=e2e&q=e2e_echo');
    await page.getByRole('button', { name: folderName, exact: true }).click();
    await page.getByRole('button', { name: 'Edit tool e2e_echo', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit e2e_echo' });
    await expect(dialog).toBeVisible();

    await expect(dialog.getByLabel('Display name')).toHaveValue(displayName);
    await expect(
      dialog.getByRole('button', { name: `Remove tag ${tag}`, exact: true }),
    ).toBeVisible();
    await expect(
      dialog.getByRole('button', { name: `Remove badge ${badge}`, exact: true }),
    ).toBeVisible();
    await expect(dialog.getByRole('combobox', { name: 'Folder', exact: true })).toHaveText(
      folderName,
    );
    await expect(dialog.getByRole('radio', { name: 'Shown', exact: true })).toBeChecked();

    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(dialog).toBeHidden();
  });

  test('a folder created from the edit dialog is chosen, and saving files the tool into it', async ({
    page,
    request,
  }) => {
    const folderName = uniq('Probes');

    await seedCredential(page);
    await gotoToolsSettled(page, '/tools?tags=e2e&q=e2e_echo');
    await page.getByRole('button', { name: 'Edit tool e2e_echo', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit e2e_echo' });
    await expect(dialog).toBeVisible();
    const folderPicker = dialog.getByRole('combobox', { name: 'Folder', exact: true });
    await expect(folderPicker).toHaveText('No folder');

    // The inline create makes the folder and selects it in the picker.
    await dialog.getByRole('button', { name: 'New folder', exact: true }).click();
    await dialog.getByRole('textbox', { name: 'New folder name', exact: true }).fill(folderName);
    await dialog.getByRole('button', { name: 'Create', exact: true }).click();
    await expect(folderPicker).toHaveText(folderName);
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(dialog).toBeHidden();

    // API: the folder exists at the root and the tool's row points at it.
    await expect
      .poll(async () => {
        const meta = (await (
          await request.get('/api/tool-meta', { headers: apiHeaders() })
        ).json()) as {
          data: {
            meta: { tool_name: string; folder_id: string | null }[];
            folders: { id: string; parent_id: string | null; name: string }[];
          };
        };
        const folder = meta.data.folders.find((f) => f.name === folderName);
        const row = meta.data.meta.find((r) => r.tool_name === 'e2e_echo');
        return folder === undefined
          ? null
          : { parent: folder.parent_id, filed: row?.folder_id === folder.id };
      })
      .toEqual({ parent: null, filed: true });

    // UI: the tool has left the root for the new folder.
    const folderButton = page.getByRole('button', { name: folderName, exact: true });
    await expect(folderButton).toBeVisible();
    await expect(page.getByRole('link', { name: 'Open tool e2e_echo', exact: true })).toBeHidden();
    await folderButton.click();
    await expect(page.getByRole('link', { name: 'Open tool e2e_echo', exact: true })).toBeVisible();
  });

  test('folder explorer: a filed tool lives inside its folder, reached via the breadcrumb', async ({
    page,
    request,
  }) => {
    const folderName = uniq('Probes');
    const folderId = await createFolder(request, folderName);
    await upsert(request, 'e2e_echo', { folder_id: folderId });

    await seedCredential(page);
    // Folders are never tag- or name-filtered, so the `e2e` and name filters narrow only the
    // tool list: the folder stays offered and the absence assertions run against a short,
    // fully-merged list.
    await gotoToolsSettled(page, '/tools?tags=e2e&q=e2e_echo');

    // At the root the folder is offered as a subfolder to open; the filed tool is NOT
    // listed. `exact` so a longer-named tool at the root never substring-matches e2e_echo.
    const folderButton = page.getByRole('button', { name: folderName, exact: true });
    await expect(folderButton).toBeVisible();
    await expect(page.getByRole('link', { name: `Open tool e2e_echo`, exact: true })).toBeHidden();

    // Opening the folder navigates inward; the breadcrumb shows the path and the tool
    // appears in the folder's flat list.
    await folderButton.click();
    const breadcrumb = page.getByRole('navigation', { name: 'Folder path' });
    await expect(breadcrumb.getByRole('button', { name: folderName, exact: true })).toHaveAttribute(
      'aria-current',
      'page',
    );
    await expect(page.getByRole('link', { name: `Open tool e2e_echo`, exact: true })).toBeVisible();

    // The root crumb navigates back out.
    await breadcrumb.getByRole('button', { name: 'All tools' }).click();
    await expect(page.getByRole('link', { name: `Open tool e2e_echo`, exact: true })).toBeHidden();
  });

  test('a hidden tool is excluded from the list; unhiding via the API reveals it', async ({
    page,
    request,
  }) => {
    await upsert(request, 'generate_uuid', { hidden: true });

    await seedCredential(page);
    // The toolbox declares the native `uuid` tag on generate_uuid alone, so the list the
    // tool is asserted absent from — and then present in — is one page long.
    await gotoToolsSettled(page, '/tools?tags=uuid');

    // The filter row overflows into a static "+N more" only once the tags read has
    // COMMITTED — before that the vocabulary holds just the Untagged bucket and the
    // synthesized selected chip, and the same empty state renders for the wrong reason —
    // so the overflow anchors the absence assertions to the merged list.
    await expect(
      page.getByRole('group', { name: 'Filter tools by tag' }).getByText(/^\+\d+ more$/),
    ).toBeVisible();

    // Hidden: the merged scoped list is genuinely empty and the tool absent, with no
    // screen affordance to reveal it.
    await expect(page.getByText('No tools match')).toBeVisible();
    await expect(page.getByRole('link', { name: `Open tool generate_uuid` })).toBeHidden();

    // Unhide is a CLI/API operation (`tai tool-meta … --visibility shown`, i.e. overlay
    // `hidden:false`); once shown the tool reappears on the screen.
    await upsert(request, 'generate_uuid', { hidden: false });
    await page.reload();
    await expect(page.getByRole('link', { name: `Open tool generate_uuid` })).toBeVisible();
  });

  const editorSession = needs('kind:identity', 'kind:accounts');
  test.describe('an editor session edits the overlay', { tag: editorSession }, () => {
    test('every tool row offers Edit and a save round-trips through the API', async ({
      page,
      request,
    }) => {
      await seedCredential(page, await createMemberSession(request, 'editor'));
      // The edit gate reads the caller's capability projection; the list and its side
      // reads settle before the per-row controls are counted.
      const projection = page.waitForResponse(
        (res) => new URL(res.url()).pathname === '/api/auth/me' && res.request().method() === 'GET',
      );
      await gotoToolsSettled(page, '/tools?tags=e2e');
      expect((await projection).status()).toBe(200);

      // The page shows one slice of the tagged tools; every row on it carries its Edit.
      const rows = page.getByRole('link', { name: /^Open tool / });
      await expect(rows.first()).toBeVisible();
      const rowCount = await rows.count();
      await expect(page.getByRole('button', { name: /^Edit tool / })).toHaveCount(rowCount);

      // The name filter narrows the list to the tool under test for the save.
      await gotoToolsSettled(page, '/tools?tags=e2e&q=e2e_echo');
      await page.getByRole('button', { name: 'Edit tool e2e_echo', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Edit e2e_echo' });
      await expect(dialog).toBeVisible();
      const renamed = uniq('Edited');
      await dialog.getByLabel('Display name').fill(renamed);
      await dialog.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(dialog).toBeHidden();

      await expect
        .poll(async () => {
          const meta = (await (
            await request.get('/api/tool-meta', { headers: apiHeaders() })
          ).json()) as {
            data: { meta: { tool_name: string; display_name: string | null }[] };
          };
          return meta.data.meta.find((r) => r.tool_name === 'e2e_echo')?.display_name ?? null;
        })
        .toBe(renamed);
    });
  });
});
