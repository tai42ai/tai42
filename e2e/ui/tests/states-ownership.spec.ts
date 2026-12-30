/**
 * The States page over the real stack, by the members who own what it lists and by those it is
 * shared with, in both themes. An owner declares a state, uploads a template, shares each from its
 * header and is offered every act on them; a sharee and a viewer read the same tables and are
 * offered none on what is not theirs. An attach is judged by the platform for the place chosen, a
 * template held by a state is kept, and what holds a state is told to each reader in their reach.
 */
import {
  expect,
  type APIRequestContext,
  type Browser,
  type Locator,
  type Page,
} from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import {
  apiHeaders,
  createMemberSession,
  emailOf,
  holdNext,
  principalId,
  provisionAdminSession,
  seedCredential,
  uniq,
} from './helpers';
import { pickTool } from './pickers';
import { test } from './test';

const declared = needs('kind:states', 'kind:identity', 'kind:accounts', 'mutable');
const bindsPresets = { tag: needs('kind:versioning', 'probe-tools') };

const STATE_LEAD = 'Sharing a state lets others read it and read and write its records.';
const TEMPLATE_LEAD =
  'Sharing a state template lets others attach it on their states; it cannot be deleted while one holds it.';
const NOT_STORED =
  "A parameter left to the template's default is not stored: the default applies, also when the template changes it.";
const ATTACHED_ON_SAVE = 'This template will be attached to the state when you save.';

const NOTE_SCHEMA = { type: 'object', properties: { note: { type: 'string', title: 'Note' } } };
const COUNT_SCHEMA = { type: 'object', properties: { count: { type: 'integer' } } };

const statePath = (name: string): string => `/api/states/${name}`;
const templatePath = (name: string): string => `/api/state-templates/${name}`;

const templateDocument = (
  name: string,
  fields: Readonly<Record<string, unknown>> = {},
): Record<string, unknown> => ({
  kind: 'state-template',
  name,
  schema: COUNT_SCHEMA,
  ...fields,
});

interface StateView {
  readonly name: string;
  readonly description: string;
  readonly owner_display_name: string;
}

test.describe('', { tag: declared }, () => {
  /** What a test leaves and the session of each one's owner, the last made first. */
  let made: { readonly path: string; readonly key: string }[] = [];

  test.afterEach(async ({ request }) => {
    // A template refuses its delete while a state holds it.
    const isTemplate = ({ path }: { readonly path: string }): boolean =>
      path.startsWith(templatePath(''));
    const ending = [
      ...made.filter((thing) => !isTemplate(thing)),
      ...made.filter((thing) => isTemplate(thing)),
    ];
    made = [];
    for (const { path, key } of ending) await send(request, key, 'delete', path);
  });

  /** Send `key`'s `method` on `path`, which is admitted; what it answers. */
  async function send(
    request: APIRequestContext,
    key: string,
    method: 'get' | 'post' | 'put' | 'delete',
    path: string,
    data?: unknown,
  ): Promise<unknown> {
    const answer = await request[method](path, {
      headers: apiHeaders(key),
      ...(data === undefined ? {} : { data }),
    });
    expect(answer.status(), `${method} ${path}: ${await answer.text()}`).toBe(200);
    return ((await answer.json()) as { data: unknown }).data;
  }

  /** Declare a state of one `note`, `key`'s own; its name. */
  async function createState(request: APIRequestContext, key: string): Promise<string> {
    const name = uniq('state');
    await send(request, key, 'put', statePath(name), {
      declaration: {
        description: '',
        schema: NOTE_SCHEMA,
        subject_kinds: ['thread'],
        default_subject_kind: 'thread',
      },
    });
    made.unshift({ path: statePath(name), key });
    return name;
  }

  const templateName = (): string => uniq('template').replace('_', '-');

  /** Make a template of `fields` over one `count`, `key`'s own; its name. */
  async function createTemplate(
    request: APIRequestContext,
    key: string,
    fields?: Readonly<Record<string, unknown>>,
  ): Promise<string> {
    const name = templateName();
    await send(request, key, 'put', templatePath(name), {
      document: templateDocument(name, fields),
    });
    made.unshift({ path: templatePath(name), key });
    return name;
  }

  const attach = (
    request: APIRequestContext,
    key: string,
    state: string,
    template: string,
  ): Promise<unknown> =>
    send(request, key, 'put', `${statePath(state)}/attachments/${template}`, { path: ['box'] });

  /** Share what stands at `path`, `key`'s own, with the principals of `sharees`. */
  async function share(
    request: APIRequestContext,
    key: string,
    path: string,
    ...sharees: readonly string[]
  ): Promise<void> {
    await send(request, key, 'post', `${path}/share`, {
      with: await Promise.all(sharees.map((sharee) => principalId(request, sharee))),
    });
  }

  const readState = async (
    request: APIRequestContext,
    key: string,
    name: string,
  ): Promise<StateView> => (await send(request, key, 'get', statePath(name))) as StateView;

  /** Open the States page at `search` as the holder of `key`. */
  async function openStates(
    page: Page,
    key: string,
    search: Readonly<Record<string, string>> = {},
  ): Promise<void> {
    await seedCredential(page, key);
    await page.goto(`/states?${new URLSearchParams(search).toString()}`);
    await expect(page.getByRole('heading', { name: 'States', level: 1 })).toBeVisible();
  }

  /** A page of another member's own browser; the caller ends it with its context. */
  const pageBeside = async (browser: Browser): Promise<Page> =>
    (await browser.newContext()).newPage();

  const stateRow = (page: Page, name: string): Locator => page.getByTestId(`state-row-${name}`);

  const catalogRow = (page: Page, name: string): Locator =>
    page
      .getByRole('row')
      .filter({ has: page.getByRole('link', { name: `Open template ${name}`, exact: true }) });

  const stateDetail = (page: Page): Locator => page.getByTestId('state-detail');
  const templateDetail = (page: Page): Locator => page.getByTestId('state-template-detail');

  /** The attachments' row of `template` in the open state. */
  const attachmentRow = (page: Page, template: string): Locator =>
    stateDetail(page).getByRole('row').filter({ hasText: template }).filter({ hasText: 'box' });

  const button = (scope: Page | Locator, name: string): Locator =>
    scope.getByRole('button', { name, exact: true });

  /** Whose the row's record is and whom it is shared with. */
  async function expectOwnership(row: Locator, owner: string, visibility: string): Promise<void> {
    await expect(row.getByText(owner, { exact: true })).toBeVisible();
    await expect(row.getByText(visibility, { exact: true })).toBeVisible();
  }

  /** Upload `document` through the file input `input`, from a file of another name. */
  const upload = (input: Locator, document: Readonly<Record<string, unknown>>): Promise<void> =>
    input.setInputFiles({
      name: 'upload.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify(document)),
    });

  /**
   * Share the `kind` `name` from the header of `detail` with the principal `person`, then take it
   * back: `shared` runs while it is shared.
   */
  async function shareAndTakeBack(
    page: Page,
    detail: Locator,
    [kind, name, lead]: readonly [string, string, string],
    person: string,
    shared: () => Promise<void>,
  ): Promise<void> {
    const header = detail.locator('header');
    const open = button(header, `Share ${kind} ${name}`);
    const dialog = page.getByRole('dialog', { name: `Share ${name}`, exact: true });
    await expect(header.getByText('Private', { exact: true })).toBeVisible();

    await open.click();
    await expect(dialog).toContainText(lead);
    await expect(dialog.getByRole('radio', { name: 'Everyone in this deployment' })).toBeEnabled();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(open).toBeFocused();

    await open.click();
    await dialog.getByRole('radio', { name: 'Named people' }).click();
    // Only an administrator lists people, so a member types the person's id.
    await dialog.getByLabel('Person id', { exact: true }).fill(person);
    await button(dialog, 'Add person').click();
    await button(dialog, 'Share').click();
    await expect(dialog).toBeHidden();
    await expect(header.getByText('Shared with 1', { exact: true })).toBeVisible();
    await shared();

    await open.click();
    await button(dialog, 'Unshare').click();
    await expect(dialog).toBeHidden();
    await expect(header.getByText('Private', { exact: true })).toBeVisible();
  }

  /** Every act on the open state `name` and its attachment is its owner's alone. */
  async function expectActs(page: Page, name: string, offered: boolean): Promise<void> {
    const count = offered ? 1 : 0;
    const detail = stateDetail(page);
    await expect(detail.getByRole('heading', { name, level: 2 })).toBeVisible();
    await expect(button(detail, `Share state ${name}`)).toHaveCount(count);
    await expect(button(detail, 'Delete state')).toHaveCount(count);
    await expect(button(detail, 'Attach template')).toHaveCount(count);
    await expect(button(detail, 'Edit declarations')).toHaveCount(count);
    await expect(button(detail, 'Detach')).toHaveCount(count);
    await detail.getByRole('tab', { name: 'Declaration', exact: true }).click();
    await expect(detail.getByText('Base schema').first()).toBeVisible();
    await expect(button(detail, 'Save')).toHaveCount(count);
  }

  for (const scheme of ['light', 'dark'] as const) {
    test.describe(`in the ${scheme} theme`, () => {
      test.use({ colorScheme: scheme });

      test('a member declares a state, shares it from its header and takes it back', async ({
        page,
        request,
      }) => {
        const owner = await createMemberSession(request, 'editor');
        const named = await createMemberSession(request, 'editor');
        const theirs = await createState(request, named);
        const name = uniq('state');

        await openStates(page, owner);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await button(page, 'Declare state').first().click();
        const dialog = page.getByRole('dialog', { name: 'Declare a state' });
        const nameField = dialog.getByRole('textbox', { name: 'Name', exact: true });
        await dialog.getByLabel('Base schema JSON').fill(JSON.stringify(NOTE_SCHEMA));
        const kinds = dialog.getByLabel('Subject kinds');
        await kinds.pressSequentially('thread');
        await kinds.press('Enter');
        await nameField.fill('Upper');
        await expect(
          dialog.getByText('Lowercase letters, digits, `_` and `-` only.'),
        ).toBeVisible();
        await expect(button(dialog, 'Declare')).toBeDisabled();
        // A name another member holds is refused in the server's words, and is not told as held.
        await nameField.fill(theirs);
        await button(dialog, 'Declare').click();
        await expect(
          dialog.getByText(`state ${theirs} is not yours or does not exist`),
        ).toBeVisible();
        await nameField.fill(name);
        await button(dialog, 'Declare').click();
        await expect(dialog).toBeHidden();
        made.unshift({ path: statePath(name), key: owner });
        await page.waitForURL((url) => url.searchParams.get('state') === name);
        await expect(stateDetail(page).getByRole('heading', { name, level: 2 })).toBeVisible();

        await shareAndTakeBack(
          page,
          stateDetail(page),
          ['state', name, STATE_LEAD],
          await principalId(request, named),
          async () => {
            await expectOwnership(stateRow(page, name), 'You', 'Shared with 1');
            expect((await readState(request, named, name)).name).toBe(name);
          },
        );
        await expectOwnership(stateRow(page, name), 'You', 'Private');
        for (const column of ['Owner', 'Visibility']) {
          await expect(page.getByRole('columnheader', { name: column, exact: true })).toBeVisible();
        }
      });

      test('an upload is stored under its document’s name, and a refused one says the server’s text', async ({
        page,
        request,
      }) => {
        const owner = await createMemberSession(request, 'editor');
        const named = await createMemberSession(request, 'editor');
        const [state, template] = [uniq('state'), templateName()];

        await openStates(page, owner);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        const stateInput = page
          .locator('header')
          .filter({ has: page.getByRole('heading', { name: 'All states' }) })
          .locator('input[type="file"]');
        await upload(stateInput, {
          kind: 'state',
          name: state,
          schema: NOTE_SCHEMA,
          subject_kinds: ['thread'],
          default_subject_kind: 'thread',
        });
        await expectOwnership(stateRow(page, state), 'You', 'Private');
        made.unshift({ path: statePath(state), key: owner });

        await openStates(page, owner, { state, tab: 'templates' });
        const templateInput = page.getByTestId('template-upload-input');
        await upload(templateInput, templateDocument('under_score'));
        await expect(
          page.getByText("template name 'under_score' must match", { exact: false }),
        ).toBeVisible();
        await upload(templateInput, templateDocument(template));
        const row = catalogRow(page, template);
        await expectOwnership(row, 'You', 'Private');
        made.unshift({ path: templatePath(template), key: owner });

        await row.getByRole('link', { name: `Open template ${template}` }).click();
        await shareAndTakeBack(
          page,
          templateDetail(page),
          ['state template', template, TEMPLATE_LEAD],
          await principalId(request, named),
          async () => {
            await send(request, named, 'get', templatePath(template));
          },
        );
      });

      for (const role of ['editor', 'viewer'] as const) {
        test(`a sharee who is ${role} reads the state and its attachment and is offered no act on them`, async ({
          page,
          request,
        }) => {
          const owner = await createMemberSession(request, 'editor');
          const sharee = await createMemberSession(request, role);
          const template = await createTemplate(request, owner);
          const state = await createState(request, owner);
          await attach(request, owner, state, template);
          await openStates(page, sharee);
          await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
          await expect(page.getByText('No states declared', { exact: true })).toBeVisible();

          await share(request, owner, statePath(state), sharee);
          const { owner_display_name: ownerName } = await readState(request, sharee, state);
          await openStates(page, sharee, { state, tab: 'templates' });
          await expectOwnership(stateRow(page, state), ownerName, 'Shared with 1');
          // The template was never shared: its attachment is read with the state, its catalog row is not.
          await expect(attachmentRow(page, template)).toBeVisible();
          await expect(catalogRow(page, template)).toHaveCount(0);
          await expectActs(page, state, false);
          await expect(button(page, 'Declare state')).toHaveCount(role === 'viewer' ? 0 : 1);

          await share(request, owner, templatePath(template), sharee);
          await openStates(page, sharee, { state, tab: 'templates' });
          const row = catalogRow(page, template);
          await expectOwnership(row, ownerName, 'Shared with 1');
          await expect(button(row, 'Delete')).toHaveCount(0);
          await row.getByRole('link', { name: `Open template ${template}` }).click();
          const header = templateDetail(page).locator('header');
          await expect(header.getByText('Shared with 1', { exact: true })).toBeVisible();
          await expect(header.getByRole('button')).toHaveCount(0);
        });
      }

      test('an owner is offered every act, and none where their role only reads', async ({
        page,
        request,
        browser,
      }) => {
        const admin = await provisionAdminSession(request);
        const owner = await createMemberSession(request, 'editor');
        const viewer = await createMemberSession(request, 'viewer');
        const template = await createTemplate(request, owner);
        const state = await createState(request, owner);
        await attach(request, owner, state, template);

        await openStates(page, owner, { state, tab: 'templates' });
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await expect(attachmentRow(page, template)).toBeVisible();
        await expect(button(catalogRow(page, template), 'Delete')).toHaveCount(1);
        await expectActs(page, state, true);

        const moves = [`states/${state}`, `state-templates/${template}`];
        const moveTo = async (to: string): Promise<void> => {
          for (const thing of moves) {
            await send(request, admin, 'post', `/api/ownership/team-things/${thing}/transfer`, {
              to: await principalId(request, to),
            });
          }
        };
        await moveTo(viewer);
        const viewersPage = await pageBeside(browser);
        try {
          await openStates(viewersPage, viewer, { state, tab: 'templates' });
          await expectOwnership(stateRow(viewersPage, state), 'You', 'Private');
          await expectOwnership(catalogRow(viewersPage, template), 'You', 'Private');
          await expect(attachmentRow(viewersPage, template)).toBeVisible();
          await expect(button(catalogRow(viewersPage, template), 'Delete')).toHaveCount(0);
          await expect(
            viewersPage.getByText('Uploading a template is outside your access.'),
          ).toBeVisible();
          await expect(
            viewersPage.getByText('Declaring a state is outside your access.'),
          ).toBeVisible();
          await expectActs(viewersPage, state, false);
        } finally {
          await moveTo(owner);
        }
        await viewersPage.context().close();
      });

      test('the attach dialog offers the root and the template’s own name, and says the platform’s answer for the chosen one', async ({
        page,
        request,
      }) => {
        const owner = await createMemberSession(request, 'editor');
        const template = await createTemplate(request, owner, {
          schema: NOTE_SCHEMA,
          parameters: { limit: { schema: { type: 'integer' }, default: 3 } },
          declarations: {
            schema: {
              type: 'object',
              properties: { every: { type: 'integer', title: 'Every' } },
              required: ['every'],
            },
          },
        });
        const state = await createState(request, owner);
        const checkPath = `${statePath(state)}/attachments/${template}/check`;
        const asked: unknown[] = [];
        page.on('request', (sent) => {
          if (new URL(sent.url()).pathname === checkPath) asked.push(sent.postDataJSON());
        });

        await openStates(page, owner, { state, tab: 'templates' });
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await button(stateDetail(page), 'Attach template').first().click();
        const dialog = page.getByRole('dialog', { name: `Attach template to '${state}'` });
        const place = dialog.getByRole('combobox', { name: 'Attachment path', exact: true });
        const submit = button(dialog, 'Attach');
        const collides = dialog.getByText(
          `attach of template '${template}' at the root collides with existing property 'note'`,
        );
        const pickPlace = async (name: string): Promise<void> => {
          await place.click();
          await page.getByRole('option', { name, exact: true }).click();
        };

        await dialog.getByRole('combobox', { name: 'Template', exact: true }).click();
        await page.getByRole('option', { name: new RegExp(`^${template}\\b`) }).click();
        await expect(place).toHaveText(template);
        await expect(
          dialog.getByText("Where the template's fragment composes into the document."),
        ).toBeVisible();
        await expect(
          dialog.getByRole('checkbox', { name: "Use the template's default" }),
        ).toBeChecked();
        await expect(dialog.getByText(NOT_STORED)).toBeVisible();

        // The declaration has no value yet: the form holds the attach back and asks nothing.
        await expect(submit).toBeDisabled();
        expect(asked).toEqual([]);
        await dialog.getByLabel('Every').fill('5');
        await expect(submit).toBeEnabled();
        await expect
          .poll(() => asked.at(-1))
          .toMatchObject({ path: [template], declarations: { every: 5 } });

        await place.click();
        await expect(page.getByRole('option')).toHaveCount(2);
        await page.keyboard.press('Escape');
        const release = await holdNext(page, checkPath);
        const held = page.waitForRequest((sent) => new URL(sent.url()).pathname === checkPath);
        await pickPlace('(root)');
        await held;
        await expect(collides).toHaveCount(0);
        release();
        await expect(collides).toBeVisible();
        await expect(submit).toBeDisabled();

        // An edit asks again and moves nothing.
        await dialog.getByLabel('Every').fill('6');
        await expect
          .poll(() => asked.at(-1))
          .toMatchObject({ path: [], declarations: { every: 6 } });
        await expect(place).toHaveText('(root)');
        await expect(collides).toBeVisible();

        await pickPlace(template);
        await expect(collides).toHaveCount(0);
        await expect(submit).toBeEnabled();
        await submit.click();
        await expect(dialog).toBeHidden();
        await expect(
          stateDetail(page).getByRole('table').first().getByText(template).first(),
        ).toBeVisible();
        expect(
          await send(request, owner, 'get', `${statePath(state)}/attachments/${template}`),
        ).toMatchObject({ path: [template], parameters: {}, declarations: { every: 6 } });
      });

      test('a failed check is asked again, and one refused over the records alone is said at the attach', async ({
        page,
        request,
      }) => {
        const owner = await createMemberSession(request, 'editor');
        const template = await createTemplate(request, owner, {
          schema: {
            type: 'object',
            properties: { status: { type: 'string' } },
            required: ['status'],
          },
        });
        const state = await createState(request, owner);
        await send(request, owner, 'put', `${statePath(state)}/records/agent/assistant/thread/t1`, {
          note: 'kept',
        });
        const checkPath = `${statePath(state)}/attachments/${template}/check`;
        const checks = ({ pathname }: URL): boolean => pathname === checkPath;
        await page.route(checks, (route) =>
          route.fulfill({ status: 500, json: { error: 'the store is down' } }),
        );

        await openStates(page, owner, { state, tab: 'templates' });
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await button(stateDetail(page), 'Attach template').first().click();
        const dialog = page.getByRole('dialog', { name: `Attach template to '${state}'` });
        await dialog.getByRole('combobox', { name: 'Template', exact: true }).click();
        await page.getByRole('option', { name: new RegExp(`^${template}\\b`) }).click();
        const refusal = dialog.getByRole('alert');
        await expect(refusal.filter({ hasText: 'the store is down' })).toBeVisible();
        await page.unroute(checks);
        await button(dialog, 'Retry').click();
        await expect(refusal).toHaveCount(0);

        // The Retry's own answer, for the template's place, may still be on its way.
        const answered = page.waitForResponse(
          (answer) =>
            checks(new URL(answer.url())) &&
            (answer.request().postDataJSON() as { path: string[] }).path.length === 0,
        );
        await dialog.getByRole('combobox', { name: 'Attachment path', exact: true }).click();
        await page.getByRole('option', { name: '(root)', exact: true }).click();
        expect((await answered).status()).toBe(409);
        await expect(refusal).toHaveCount(0);
        await expect(button(dialog, 'Attach')).toBeEnabled();
        await button(dialog, 'Attach').click();
        await expect(refusal).toContainText(`state '${state}' has records`);
        await expect(
          dialog.getByTestId('binding-jq-migration-program').getByRole('textbox').first(),
        ).toBeVisible();
      });

      test('a template held by states is kept, says whose hold it, and is deleted once none does', async ({
        page,
        request,
      }) => {
        const owner = await createMemberSession(request, 'editor');
        const sharee = await createMemberSession(request, 'editor');
        const template = await createTemplate(request, owner);
        const [mine, theirs] = [
          await createState(request, owner),
          await createState(request, sharee),
        ];
        await share(request, owner, templatePath(template), sharee);
        await attach(request, owner, mine, template);
        await attach(request, sharee, theirs, template);

        await openStates(page, owner, { state: mine, tab: 'templates' });
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        const row = catalogRow(page, template);
        const remove = button(row, 'Delete');
        await expect(
          row.getByText("1 of your states, 1 of others'", { exact: true }),
        ).toBeVisible();
        await expect(remove).toBeDisabled();
        await expect(remove).toHaveAttribute(
          'title',
          `state template ${template} is attached on your state(s) ${mine} and on 1 state(s) of others — detach yours; their owners detach theirs`,
        );
        await expect(page.getByText(theirs)).toHaveCount(0);

        await send(request, sharee, 'delete', `${statePath(theirs)}/attachments/${template}`);
        await button(attachmentRow(page, template), 'Detach').click();
        const dialog = page.getByRole('dialog');
        await button(dialog, 'Detach').click();
        await expect(dialog).toBeHidden();
        await expect(
          row.getByText("0 of your states, 0 of others'", { exact: true }),
        ).toBeVisible();
        await remove.click();
        await expect(dialog).toContainText(`Delete ${template}?`);
        await expect(dialog).toContainText(
          'Its document goes with it, and its jq functions where it has a jq file; a program calling those functions fails at its next run. This cannot be undone.',
        );
        await dialog.getByRole('button', { name: /^Delete/ }).click();
        await expect(dialog).toBeHidden();
        await expect(row).toHaveCount(0);
        made = made.filter(({ path }) => path !== templatePath(template));
      });

      test(
        'what holds a state is told to each reader in their reach',
        bindsPresets,
        async ({ page, request, browser }) => {
          const owner = await createMemberSession(request, 'editor');
          const sharee = await createMemberSession(request, 'editor');
          const state = await createState(request, owner);
          await share(request, owner, statePath(state), sharee);

          await openStates(page, owner, { state, tab: 'consumers' });
          await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
          await expect(page.getByText('Nothing holds this state.', { exact: true })).toBeVisible();

          const preset = uniq('preset');
          await send(request, sharee, 'post', '/api/presets', {
            name: preset,
            base_tool: 'e2e_echo',
            description: `binds ${state}`,
            fixed_kwargs: { payload: preset },
            state_binding: { states: [{ state }] },
          });
          made.unshift({ path: `/api/presets/${preset}`, key: sharee });

          const holders = (scope: Page): Locator =>
            scope.getByRole('list', { name: `Holders of ${state}` });
          await page.reload();
          await expect(holders(page).getByRole('listitem')).toHaveText([
            'preset: 1 you may not read',
          ]);
          await expect(holders(page).getByRole('link')).toHaveCount(0);

          const shareesPage = await pageBeside(browser);
          await openStates(shareesPage, sharee, { state, tab: 'consumers' });
          await expect(holders(shareesPage).getByRole('listitem')).toHaveText([
            `preset '${preset}' binds state '${state}'`,
          ]);
          await holders(shareesPage).getByRole('link').click();
          await shareesPage.waitForURL((url) => url.pathname === '/presets');
          await expect(shareesPage.getByRole('heading', { name: preset, level: 2 })).toBeVisible();
          await shareesPage.context().close();
        },
      );

      test(
        'a binding offers to attach a template on the reader’s own state alone',
        bindsPresets,
        async ({ page, request, browser }) => {
          const owner = await createMemberSession(request, 'editor');
          const sharee = await createMemberSession(request, 'editor');
          const attached = await createTemplate(request, owner);
          const [ownersOther, sharees] = [
            await createTemplate(request, owner),
            await createTemplate(request, sharee),
          ];
          const state = await createState(request, owner);
          await attach(request, owner, state, attached);
          await share(request, owner, statePath(state), sharee);

          /** Bind the state in a new preset's form, on `scope` as the holder of `key`; the form's dialog. */
          const bindState = async (scope: Page, key: string): Promise<Locator> => {
            await seedCredential(scope, key);
            await scope.goto('/presets');
            await button(scope, 'Create preset').first().click();
            const dialog = scope.getByRole('dialog', { name: 'Create preset' });
            await pickTool(
              scope,
              dialog.getByRole('combobox', { name: 'Base tool', exact: true }),
              'e2e_echo',
            );
            await button(dialog, 'Bind state (optional)').click();
            await button(dialog, 'Attach a state').click();
            await dialog.getByRole('combobox', { name: 'State', exact: true }).click();
            await scope.getByRole('option', { name: state, exact: true }).click();
            return dialog;
          };
          const pick = (dialog: Locator, template: string): Locator =>
            dialog.getByRole('checkbox', { name: template, exact: true });

          const owners = await bindState(page, owner);
          await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
          await pick(owners, attached).click();
          await expect(owners.getByText(ATTACHED_ON_SAVE)).toHaveCount(0);
          await pick(owners, ownersOther).click();
          await expect(owners.getByText(ATTACHED_ON_SAVE)).toBeVisible();

          const shareesPage = await pageBeside(browser);
          const theirs = await bindState(shareesPage, sharee);
          await pick(theirs, attached).click();
          await expect(pick(theirs, attached)).toBeChecked();
          await expect(pick(theirs, sharees)).toHaveCount(0);
          await expect(theirs.getByText(ATTACHED_ON_SAVE)).toHaveCount(0);
          await shareesPage.context().close();
        },
      );

      test('an administrator finds the three kinds among a member’s things, disables a state and takes it over', async ({
        page,
        request,
        browser,
      }) => {
        const admin = await provisionAdminSession(request);
        const owner = await createMemberSession(request, 'editor');
        const template = await createTemplate(request, owner);
        const state = await createState(request, owner);
        const file = `${uniq('file')}.jq`;
        const library = '/api/jq-library/files';
        await send(request, owner, 'put', library, {
          files: { [file]: `def ${uniq('one')}: 1;\n` },
        });

        try {
          await seedCredential(page, admin);
          await page.goto('/members');
          await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
          await page
            .getByTestId('member-row')
            .filter({ hasText: await emailOf(request, owner) })
            .getByRole('button', { name: 'Team things…' })
            .click();
          const thing = (name: string): Locator =>
            page
              .getByTestId('team-thing-row')
              .filter({ has: page.getByRole('rowheader', { name, exact: true }) });
          for (const name of [state, template, file]) await expect(thing(name)).toBeVisible();

          /** Pick `act` on the state and confirm it. */
          const run = async (act: 'Disable' | 'Transfer', says: string): Promise<void> => {
            await button(thing(state), `Actions for ${state}`).click();
            await page.getByRole('menuitem', { name: act }).click();
            const confirming = page.getByRole('dialog', { name: `${act} ${state}` });
            await expect(confirming).toContainText(says);
            await button(confirming, act).click();
            await expect(confirming).toBeHidden();
          };
          await run('Disable', 'Its owner keeps reading it.');
          await expect(thing(state)).toContainText('Disabled');
          const ownersPage = await pageBeside(browser);
          await openStates(ownersPage, owner, { state });
          await expect(
            stateRow(ownersPage, state).getByText('Disabled', { exact: true }),
          ).toBeVisible();
          await expect(
            stateDetail(ownersPage).locator('header').getByText('Disabled', { exact: true }),
          ).toBeVisible();
          await ownersPage.context().close();

          await run('Transfer', 'The thing keeps its sharing. Its owner is told.');
          await expect(thing(state)).toHaveCount(0);
          made = made.map((left) =>
            left.path === statePath(state) ? { ...left, key: admin } : left,
          );
          await openStates(page, admin);
          await expectOwnership(stateRow(page, state), 'You', 'Private');
        } finally {
          await send(request, owner, 'put', library, { files: {} });
        }
      });
    });
  }
});
