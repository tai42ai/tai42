/**
 * The custom connectors of the Connectors screen, and the screens around them, over the real stack
 * (`build_studio_stack`).
 *
 * A connector is followed from the dialog that adds it, through whom its maker shares it with, the
 * edits and the delete that end other people's connections, to an administrator's acts on it: from
 * Team things, a person's limits and the removal of the account that made it. One whose server signs
 * its callers in is an MCP server the stack's runner serves, whose switches the spec flips. The
 * Manifest page shows the servers connectors mount, and the schedule dialog what may be scheduled.
 */
import assert from 'node:assert/strict';

import { type APIRequestContext, expect, type Locator, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import {
  accountCell,
  apiHeaders,
  awaitMutation,
  card,
  connectorRow,
  createMemberSession,
  emailOf,
  endThingsOf,
  fact,
  holdNext,
  IDP_CONTROL_URL,
  menuItem,
  mintKey,
  nameAccount,
  OAUTH_MCP_URL,
  openConnectors,
  openConnectorsBeside,
  ownConnections,
  postConfig,
  principalId,
  provisionAdminSession,
  runToolAsync,
  seedCredential,
  sharedCell,
  signIn,
  submitToolRun,
  uniq,
  waitForReloadSettle,
} from './helpers';
import { searchAndPick, toolOptionName } from './pickers';

const declared = needs(
  'kind:connectors',
  'kind:identity',
  'kind:accounts',
  'mutable',
  'helper:idp',
  'setting:fixture-connector',
);

test.describe('', { tag: declared }, () => {
  /** An installed connector, everyone's to use. */
  const WIDGETS = { connector: 'e2e_widgets', service: 'E2E Widgets' };
  /** An address nothing serves: a connector of it is connected and changed, its tools never listed. */
  const UNSERVED_MCP_URL = 'http://127.0.0.1:9/mcp';
  /** An address that answers and publishes no sign-in. */
  const UNSIGNED_URL = `${IDP_CONTROL_URL}/mcp`;

  /** The sessions whose things a test makes, each added as the test signs its member in. */
  let makers: string[] = [];
  /** The presets a test makes, each with its owner's session. */
  let presets: { readonly name: string; readonly key: string }[] = [];

  test.afterEach(async ({ request }) => {
    const ending = { makers, presets };
    makers = [];
    presets = [];
    for (const { name, key } of ending.presets) await deletePreset(request, key, name);
    for (const key of ending.makers) await endThingsOf(request, key);
  });

  /** `key`'s session, its things ended with the test. */
  function making(key: string): string {
    makers.push(key);
    return key;
  }

  /** `key`'s account is removed, and with it the session that would end its things. */
  function ended(key: string): void {
    makers = makers.filter((maker) => maker !== key);
  }

  /** POST `data` to `path` as `key`'s principal. */
  async function send(
    request: APIRequestContext,
    key: string,
    path: string,
    data: Record<string, unknown> = {},
  ): Promise<void> {
    const sent = await request.post(path, { headers: apiHeaders(key), data });
    expect(sent.status(), await sent.text()).toBe(200);
  }

  const shareConnector = (
    request: APIRequestContext,
    key: string,
    connector: string,
    people: readonly string[],
  ): Promise<void> => send(request, key, `/api/connectors/${connector}/share`, { with: people });

  const unshareConnector = (
    request: APIRequestContext,
    key: string,
    connector: string,
  ): Promise<void> => send(request, key, `/api/connectors/${connector}/unshare`);

  /** Make a custom connector, of `UNSERVED_MCP_URL` with no credential but where `given` says; its id. */
  async function createConnector(
    request: APIRequestContext,
    key: string,
    displayName: string,
    given: Record<string, unknown> = {},
  ): Promise<string> {
    const created = await request.post('/api/connectors', {
      headers: apiHeaders(key),
      data: {
        name: uniq('board'),
        display_name: displayName,
        type: 'mcp-url',
        definition: { url: UNSERVED_MCP_URL },
        credential: { kind: 'none' },
        ...given,
      },
    });
    expect(created.status(), await created.text()).toBe(201);
    return ((await created.json()) as { data: { id: string } }).data.id;
  }

  /** Make a custom connector whose server signs its callers in, and sign `key`'s principal in; its id. */
  async function createRelay(
    page: Page,
    request: APIRequestContext,
    key: string,
    service: string,
    name: string,
  ): Promise<string> {
    const connector = await createConnector(request, key, service, {
      name,
      definition: { url: `${OAUTH_MCP_URL}/mcp` },
      credential: { kind: 'oauth' },
    });
    await seedCredential(page, key);
    await page.goto(`/connectors/${connector}?connect=1`);
    const dialog = page.getByRole('dialog', { name: `Connect ${service}` });
    await signIn(page, dialog);
    await expect(dialog).toBeHidden();
    return connector;
  }

  /** Connect a custom connector that asks for no credential, as `key`'s principal. */
  const connectOpen = (request: APIRequestContext, key: string, connector: string): Promise<void> =>
    send(request, key, '/api/connections/start', {
      connector_id: connector,
      way: 'connect',
      fields: {},
    });

  /** Make a preset over `tool`, `key`'s own; a worker may still be binding a tool just listed. */
  async function createPreset(
    request: APIRequestContext,
    key: string,
    name: string,
    tool: string,
    payload: string,
  ): Promise<void> {
    await expect(async () => {
      const made = await request.post('/api/presets', {
        headers: apiHeaders(key),
        data: {
          name,
          base_tool: tool,
          description: 'a relay preset',
          fixed_kwargs: { payload },
        },
      });
      expect(made.status(), await made.text()).toBe(200);
    }).toPass({ timeout: 60_000 });
    presets.push({ name, key });
  }

  async function deletePreset(
    request: APIRequestContext,
    key: string,
    name: string,
  ): Promise<void> {
    const deleted = await request.delete(`/api/presets/${name}`, { headers: apiHeaders(key) });
    expect(deleted.status(), await deleted.text()).toBe(200);
    presets = presets.filter((preset) => preset.name !== name);
  }

  /** Change the offered tools by `press`, to the answer of its save. */
  async function pick(page: Page, press: () => Promise<void>, status: number): Promise<void> {
    const saving = awaitMutation(
      page,
      (r) =>
        /^\/api\/connectors\/[^/]+$/.test(new URL(r.url()).pathname) &&
        r.request().method() === 'PUT',
    );
    await press();
    const saved = await saving;
    expect(saved.status(), await saved.text()).toBe(status);
  }

  /** Open the add dialog at the server of an MCP server by URL. */
  async function openServerStep(page: Page): Promise<Locator> {
    await page.getByRole('button', { name: 'Add custom connector' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add custom connector' });
    await dialog.getByRole('radio', { name: 'MCP server by URL' }).click();
    await dialog.getByRole('button', { name: 'Next' }).click();
    return dialog;
  }

  /** Name the person `id` in a picker of a member, who may not list people. */
  async function typePerson(dialog: Locator, id: string): Promise<void> {
    await dialog.getByLabel('Person id', { exact: true }).fill(id);
    await dialog.getByRole('button', { name: 'Add person' }).click();
  }

  /** The connector's own Name field, which stands above those of its credential's fields. */
  const nameField = (dialog: Locator): Locator =>
    dialog.getByLabel('Name', { exact: true }).first();

  /** Press the door `door` of the server that signs its callers in. */
  async function control(
    request: APIRequestContext,
    door: string,
    data: Record<string, unknown>,
  ): Promise<void> {
    const pressed = await request.post(`${OAUTH_MCP_URL}/_control/${door}`, { data });
    expect(pressed.status(), await pressed.text()).toBe(200);
  }

  /** What the removal `removing` of an account that owns one connector reads, nothing chosen yet. */
  async function expectEndRead(removing: Locator): Promise<void> {
    await expect(removing).toContainText('Owns 1 connectors');
    await expect(removing).toContainText(
      'Their sessions end; their keys and private connections go; their command sandbox and its disks go.',
    );
    await expect(removing.getByRole('button', { name: 'Remove', exact: true })).toBeDisabled();
  }

  /** Open the removal of the member `email`, who owns one connector, read and not yet chosen. */
  async function openRemoval(
    page: Page,
    email: string,
  ): Promise<{ readonly row: Locator; readonly removing: Locator }> {
    await page.goto('/members');
    const row = page.getByTestId('member-row').filter({ hasText: email });
    await row.getByRole('button', { name: 'Remove user' }).click();
    const removing = page.getByRole('dialog', { name: `Remove ${email}?` });
    await expectEndRead(removing);
    return { row, removing };
  }

  /** Remove the member `row` shows, what becomes of their things chosen. */
  async function finishRemoval(page: Page, removing: Locator, row: Locator): Promise<void> {
    await removing.getByRole('button', { name: 'Remove', exact: true }).click();
    const done = page.getByRole('dialog', { name: 'Remove user' });
    await expect(done).toContainText('The action completed.', { timeout: 60_000 });
    await done.getByRole('button', { name: 'Done' }).click();
    await expect(row).toHaveCount(0);
  }

  test('a custom connector made for everyone is listed for another member until it is deleted', async ({
    page,
    request,
    browser,
  }) => {
    const maker = making(await createMemberSession(request, 'editor'));
    const member = await createMemberSession(request, 'editor');
    const service = `Alerts ${uniq('board')}`;
    const description = `What ${service} raised`;
    const name = service.toLowerCase().replace(' ', '_');

    await openConnectors(page, maker);
    await page.getByRole('button', { name: 'Add custom connector' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add custom connector' });
    const byCommand = dialog.getByRole('radio', { name: 'MCP server by command' });
    await expect(byCommand).toBeDisabled();
    await expect(byCommand).toHaveAccessibleDescription(
      /The deployment runs no command servers: CONNECTORS_COMMAND_IMAGE is not set\.$/,
    );
    await dialog.getByRole('radio', { name: 'MCP server by URL' }).click();
    await dialog.getByRole('button', { name: 'Next' }).click();
    await dialog.getByLabel('URL', { exact: true }).fill(UNSERVED_MCP_URL);
    await dialog.getByRole('button', { name: 'Add Headers' }).click();
    await dialog.getByLabel('Headers 1 name', { exact: true }).fill('X-Board');
    await dialog.getByLabel('Headers 1 value', { exact: true }).fill('relay');
    await dialog.getByRole('button', { name: 'Add Headers' }).click();
    await dialog.getByLabel('Headers 2 name', { exact: true }).fill('X-Status');
    await dialog.getByRole('button', { name: 'Remove Headers 2' }).click();
    await dialog.getByLabel('Display name', { exact: true }).fill(service);
    await dialog.getByLabel('Description (optional)', { exact: true }).fill(description);
    await dialog.getByRole('radio', { name: 'No credential' }).click();
    await dialog.getByRole('button', { name: 'Next' }).click();
    await dialog.getByRole('radio', { name: 'Everyone in this deployment' }).click();
    const creating = awaitMutation(
      page,
      (r) => new URL(r.url()).pathname === '/api/connectors' && r.request().method() === 'POST',
    );
    await dialog.getByRole('button', { name: 'Create' }).click();
    const created = await creating;
    expect(created.status(), await created.text()).toBe(201);
    await dialog.getByRole('button', { name: 'Skip for now' }).click();
    await expect(dialog).toBeHidden();

    const row = connectorRow(page, service);
    await expect(row).toContainText('Custom · yours');
    // Its tools are served under a name made of the display name.
    await expect(row).toContainText(`Tools: ${name}__…`);
    await expect(row).toContainText(description);
    await expect(accountCell(row)).toHaveText('Not connected');

    const beside = await openConnectorsBeside(browser, member);
    const listed = connectorRow(beside, service);
    await expect(listed).toContainText('Custom · ');
    await expect(listed).not.toContainText('yours');
    // Everyone it is made for reads what its maker declared.
    await listed.getByRole('link', { name: service, exact: true }).click();
    await expect(beside.getByRole('main')).toContainText(description);
    await expect(card(beside, 'Tools')).toHaveText(/No tools listed yet\.$/);
    const about = card(beside, 'About');
    await expect(fact(about, 'Type')).toHaveText('MCP server by URL');
    await expect(fact(about, 'Name')).toContainText(`Tools are named ${name}__<tool>.`);
    await expect(fact(about, 'URL')).toHaveText(UNSERVED_MCP_URL);
    await expect(fact(about, 'Headers')).toContainText('X-Board: relay');
    await expect(fact(about, 'Headers')).not.toContainText('X-Status');
    await expect(about).toContainText(
      "These values are the maker's and the same for everyone who connects.",
    );
    await expect(fact(about, 'Reach')).toHaveText('Everyone');
    await expect(fact(about, 'Owner')).toHaveText(await emailOf(request, maker));

    await row.getByRole('button', { name: `Actions for ${service}` }).click();
    await page.getByRole('menuitem', { name: 'Delete' }).click();
    const deleting = awaitMutation(
      page,
      (r) =>
        /^\/api\/connectors\/[^/]+$/.test(new URL(r.url()).pathname) &&
        r.request().method() === 'DELETE',
    );
    const removing = page.getByRole('dialog', { name: `Delete ${service}?` });
    await expect(removing).toContainText('This removes the connector.');
    await expect(removing).toContainText('Agents lose its tools at their next turn.');
    await removing.getByRole('button', { name: 'Delete' }).click();
    const deletion = await deleting;
    expect(deletion.status(), await deletion.text()).toBe(200);
    await expect(page.getByText('Deleted.', { exact: true })).toBeVisible();
    await expect(row).toHaveCount(0);

    await beside.reload();
    await expect(beside.getByText('This connector is not yours or does not exist.')).toBeVisible();
    await openConnectors(beside, member);
    await expect(connectorRow(beside, WIDGETS.service)).toBeVisible();
    await expect(listed).toHaveCount(0);
    await beside.context().close();
  });

  test("a maker's edit and delete end other people's connections, who read why and connect again", async ({
    page,
    request,
    browser,
  }) => {
    test.slow();
    const maker = making(await createMemberSession(request, 'editor'));
    const member = making(await createMemberSession(request, 'editor'));
    const service = `Alerts ${uniq('board')}`;
    const moved = `Status ${uniq('board')}`;
    const connector = await createConnector(request, maker, service);
    await connectOpen(request, maker, connector);

    await openConnectors(page, maker);
    const row = connectorRow(page, service);
    // Among the connectors people made, no installed one stands.
    const filters = page.getByRole('group', { name: 'Filter connectors' });
    await filters.getByRole('radio', { name: 'Custom', exact: true }).click();
    await expect(connectorRow(page, WIDGETS.service)).toHaveCount(0);
    await expect(row.getByText('Custom', { exact: true })).toBeVisible();
    await filters.getByRole('radio', { name: 'All', exact: true }).click();
    await expect(connectorRow(page, WIDGETS.service)).toBeVisible();
    await row.getByRole('button', { name: `Actions for ${service}` }).click();
    await page.getByRole('menuitem', { name: 'Share…' }).click();
    const sharing = page.getByRole('dialog', { name: `Share ${service}` });
    await sharing.getByRole('radio', { name: 'Named people' }).click();
    // Only an administrator lists people, so a member types the person's id.
    await sharing.getByLabel('Person id', { exact: true }).fill(await principalId(request, member));
    await sharing.getByRole('button', { name: 'Add person' }).click();
    await sharing.getByRole('button', { name: 'Share', exact: true }).click();
    await expect(sharing).toBeHidden();

    const beside = await openConnectorsBeside(browser, member);
    const theirs = connectorRow(beside, service);
    await theirs.getByRole('button', { name: `Connect ${service}` }).click();
    const connecting = beside.getByRole('dialog', { name: `Connect ${service}` });
    await expect(connecting).toContainText(`${service} takes no credential.`);
    await connecting.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect(connecting).toBeHidden({ timeout: 60_000 });
    await expect(accountCell(theirs)).toHaveText('Connected');
    // Whoever it is shared with reads what it is, and is offered none of its maker's acts.
    await theirs.getByRole('link', { name: service, exact: true }).click();
    await expect(fact(card(beside, 'About'), 'Credential')).toHaveText('No credential');
    // Nothing answers at its address.
    await expect(card(beside, 'Your connection')).toContainText(
      'Some sub-services did not respond',
      { timeout: 60_000 },
    );
    await expect(card(beside, 'Danger zone')).toHaveCount(0);
    await beside.getByRole('button', { name: `Actions for ${service}` }).click();
    await expect(beside.getByRole('menuitem', { name: 'Disconnect' })).toBeVisible();
    await expect(beside.getByRole('menuitem', { name: 'Edit' })).toHaveCount(0);
    await expect(beside.getByRole('menuitem', { name: 'Share…' })).toHaveCount(0);

    // The count of other people's connections is read with the list.
    await page.reload();
    await row.getByRole('button', { name: `Actions for ${service}` }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();
    const editing = page.getByRole('dialog', { name: `Edit ${service}` });
    await expect(editing.getByLabel('Name', { exact: true })).not.toBeEditable();
    await editing.getByLabel('URL', { exact: true }).fill(`${UNSERVED_MCP_URL}/moved`);
    await editing.getByLabel('Display name', { exact: true }).fill(moved);
    await editing.getByRole('button', { name: 'Save', exact: true }).click();
    const confirming = page.getByRole('dialog', { name: `Save ${service}?` });
    await expect(confirming).toContainText(
      'This changes the server 2 connections were made for (1 of other people). They are revoked, and their owners connect again.',
    );
    await confirming.getByRole('button', { name: 'Save and revoke' }).click();
    await expect(editing).toBeHidden();
    await expect(page.getByText('Saved. Revoked 2 connections.', { exact: true })).toBeVisible();

    await openConnectors(beside, member);
    const changed = connectorRow(beside, moved);
    await expect(accountCell(changed)).toContainText('Revoked');
    await expect(accountCell(changed)).toContainText(`${moved} was changed`);
    await changed.getByRole('button', { name: `Reconnect ${moved}` }).click();
    const again = beside.getByRole('dialog', { name: `Reconnect ${moved}` });
    await again.getByRole('button', { name: 'Reconnect' }).click();
    await expect(again).toBeHidden({ timeout: 60_000 });
    await expect(accountCell(changed)).toHaveText('Connected');

    await page.reload();
    await connectorRow(page, moved).getByRole('link', { name: moved, exact: true }).click();
    await card(page, 'Danger zone').getByRole('button', { name: 'Delete connector' }).click();
    const deleting = page.getByRole('dialog', { name: `Delete ${moved}?` });
    await expect(deleting).toContainText(
      'This removes the connector and revokes its 1 connection (1 of other people), who read why on their Connectors screen.',
    );
    await deleting.getByRole('button', { name: 'Delete' }).click();
    await expect(page.getByText('Deleted. Revoked 1 connection.', { exact: true })).toBeVisible();
    await expect(connectorRow(page, WIDGETS.service)).toBeVisible();
    await expect(connectorRow(page, moved)).toHaveCount(0);

    await beside.reload();
    const lost = card(beside, 'Connections you cannot use');
    await expect(lost).toContainText(moved);
    await expect(lost).toContainText('Revoked');
    await expect(lost).toContainText('does not exist');
    await lost.getByRole('button', { name: 'Disconnect' }).click();
    await beside
      .getByRole('dialog', { name: `Disconnect ${moved}?` })
      .getByRole('button', { name: 'Disconnect' })
      .click();
    await expect(lost).toHaveCount(0);
    await beside.context().close();
  });

  test('an administrator disables, enables and takes over a custom connector', async ({
    page,
    request,
    browser,
  }) => {
    test.slow();
    const admin = making(await provisionAdminSession(request));
    const maker = making(await createMemberSession(request, 'editor'));
    const member = making(await createMemberSession(request, 'editor'));
    const service = `Alerts ${uniq('board')}`;
    const people = [await principalId(request, member), await principalId(request, admin)];
    const connector = await createConnector(request, maker, service, { with: people });
    for (const key of [maker, member, admin]) await connectOpen(request, key, connector);
    // An administrator's connection is the one everybody else is served.
    const [theirs] = await ownConnections(request, admin);
    assert(theirs, 'the administrator holds a connection');
    await send(request, admin, `/api/connections/${theirs.connection_id}/share`, {
      with: '*',
    });
    await unshareConnector(request, maker, connector);

    const unnamed = await nameAccount(page, connector, 'alice');
    await openConnectors(page, admin);
    const lost = card(page, 'Connections you cannot use');
    await expect(lost).toContainText(service);
    await expect(lost.getByText('Shared', { exact: true })).toBeVisible();
    await expect(lost).toContainText('Not available: ');
    await expect(lost.getByText(/^Connected \S/)).toBeVisible();
    await expect(lost.getByText('alice', { exact: true })).toBeVisible();
    await lost.getByRole('button', { name: 'Disconnect' }).click();
    const ending = page.getByRole('dialog', { name: 'Disconnect alice?' });
    await expect(ending).toContainText(
      'Everyone without another connection, and whoever names it, loses it.',
    );
    await ending.getByRole('button', { name: 'Cancel' }).click();
    await unnamed();

    const thing = page.getByTestId('team-thing-row').filter({ hasText: connector });
    /** Open the Team things of `key`'s member. */
    const openThingsOf = async (key: string): Promise<void> => {
      await page.goto('/members');
      await page
        .getByTestId('member-row')
        .filter({ hasText: await emailOf(request, key) })
        .getByRole('button', { name: 'Team things…' })
        .click();
    };
    /** Pick `act` from the connector's menu and confirm it. */
    const run = async (act: 'Disable' | 'Enable' | 'Transfer', says: string): Promise<void> => {
      await thing.getByRole('button', { name: `Actions for ${connector}` }).click();
      await page.getByRole('menuitem', { name: act }).click();
      const confirming = page.getByRole('dialog', { name: `${act} ${connector}` });
      await expect(confirming).toContainText(says);
      if (act === 'Transfer') {
        // The administrator's own principal is preselected.
        await expect(confirming.getByRole('combobox', { name: 'New owner' })).toContainText(
          '(you)',
        );
      }
      await confirming.getByRole('button', { name: act, exact: true }).click();
      await expect(confirming).toBeHidden();
    };
    const ended = 'can no longer be used, run or fired. Its owner keeps reading it.';
    const again = 'can be used, run and fired again.';
    await openThingsOf(maker);
    await run('Disable', ended);
    await expect(thing).toContainText('Disabled');
    await run('Enable', again);
    await expect(thing).toContainText('Enabled');
    await run('Disable', ended);
    await expect(thing).toContainText('Disabled');
    // A disabled connector is still its maker's to share.
    await shareConnector(request, maker, connector, people);

    const makersPage = await openConnectorsBeside(browser, maker);
    const row = connectorRow(makersPage, service);
    await expect(row).toContainText('Disabled by an administrator');
    await expect(accountCell(row)).toContainText('· not available');
    await expect(sharedCell(row)).toContainText('Shared');
    await expect(sharedCell(row)).toContainText('· not available');
    // The one act on a connection that is not available is its end.
    await expect(row.getByRole('link', { name: `Manage: ${service}` })).toBeVisible();
    await expect(await menuItem(makersPage, service, 'Disconnect')).toBeVisible();
    for (const act of ['Reconnect', 'Share with everyone', 'Unshare']) {
      await expect(makersPage.getByRole('menuitem', { name: act, exact: true })).toHaveCount(0);
    }
    await makersPage.keyboard.press('Escape');
    await row.getByRole('link', { name: service, exact: true }).click();
    const notAvailable = `Not available: connector ${connector} is disabled`;
    await expect(card(makersPage, 'Your connection')).toContainText(notAvailable);
    await expect(card(makersPage, 'Shared connection')).toContainText(notAvailable);
    const membersPage = await openConnectorsBeside(browser, member);
    const unusable = card(membersPage, 'Connections you cannot use');
    await expect(unusable).toContainText(notAvailable);
    await expect(connectorRow(membersPage, service)).toHaveCount(0);
    await membersPage.goto(`/connectors/${connector}`);
    await expect(
      membersPage.getByText('This connector is disabled by an administrator.'),
    ).toBeVisible();

    await run('Transfer', 'The thing keeps its sharing. Its owner is told.');
    await expect(thing).toHaveCount(0);
    await openConnectors(makersPage, maker);
    await expect(connectorRow(makersPage, WIDGETS.service)).toBeVisible();
    await expect(row).toHaveCount(0);
    await openThingsOf(admin);
    await expect(thing).toContainText('Disabled');
    await run('Enable', again);
    // Shared and enabled, it is no longer a thing the view lists.
    await expect(thing).toHaveCount(0);

    await openConnectors(page, admin);
    const taken = connectorRow(page, service);
    await expect(taken).toContainText('Custom · yours');
    await expect(taken).not.toContainText('Disabled by an administrator');
    await expect(accountCell(taken)).toContainText('Shared');
    await openConnectors(membersPage, member);
    await expect(accountCell(connectorRow(membersPage, service))).toHaveText('Connected');
    await makersPage.context().close();
    await membersPage.context().close();
  });

  test(
    'a connector whose server signs its callers in holds its name while used, and a sign-in it loses is made again',
    { tag: needs('helper:oauth-mcp-server') },
    async ({ page, request }) => {
      test.slow();
      const maker = making(await createMemberSession(request, 'editor'));
      const board = uniq('board');
      const service = `Relay ${board}`;
      const name = `relay_${board}`;

      await openConnectors(page, maker);
      await page.getByRole('button', { name: 'Add custom connector' }).click();
      const dialog = page.getByRole('dialog', { name: 'Add custom connector' });
      await dialog.getByRole('radio', { name: 'MCP server by URL' }).click();
      await dialog.getByRole('button', { name: 'Next' }).click();
      await dialog.getByLabel('URL', { exact: true }).fill(`${OAUTH_MCP_URL}/mcp`);
      await dialog.getByLabel('Display name', { exact: true }).fill(service);
      await expect(dialog.getByText(`Sign-in found at ${OAUTH_MCP_URL}`)).toBeVisible();
      await expect(dialog.getByRole('radio', { name: 'Sign in (OAuth)' })).toBeChecked();
      await dialog.getByRole('button', { name: 'Next' }).click();
      await expect(dialog.getByRole('radio', { name: 'Only me' })).toBeChecked();
      await dialog.getByRole('button', { name: 'Create' }).click();
      await signIn(page, dialog);
      await expect(dialog).toBeHidden();
      const row = connectorRow(page, service);
      await expect(accountCell(row)).toHaveText('Connected');

      // The tools its server lists are its maker's to offer.
      await row.getByRole('link', { name: service, exact: true }).click();
      const offered = (tool: string): Locator =>
        card(page, 'Tools')
          .getByRole('listitem')
          .filter({ hasText: `${name}__${tool}` })
          .getByRole('checkbox', { name: 'Offered' });
      await expect(offered('echo')).toBeChecked();
      await pick(page, () => offered('ping').click(), 200);
      await expect(offered('ping')).not.toBeChecked();
      await page.reload();
      await expect(offered('ping')).not.toBeChecked();

      const payload = uniq('payload');
      const echo = () => runToolAsync(request, `${name}__echo`, { payload }, maker);
      await expect(async () => {
        expect(await echo()).toEqual({ echoed: payload });
      }).toPass({ timeout: 60_000 });

      // A preset over one of its tools holds its name.
      const preset = uniq('preset');
      await createPreset(request, maker, preset, `${name}__echo`, payload);
      await page.getByRole('button', { name: `Actions for ${service}` }).click();
      await page.getByRole('menuitem', { name: 'Edit' }).click();
      const editing = page.getByRole('dialog', { name: `Edit ${service}` });
      await editing.getByRole('button', { name: 'Rename…' }).click();
      await editing.getByLabel('Name', { exact: true }).fill(`${name}_two`);
      await editing.getByRole('button', { name: 'Save', exact: true }).click();
      const renaming = page.getByRole('dialog', { name: `Save ${service}?` });
      await expect(renaming).toContainText('Its tools are renamed.');
      await renaming.getByRole('button', { name: 'Save', exact: true }).click();
      await expect(editing).toContainText(`connector ${name} cannot be renamed`);
      await expect(editing).toContainText(preset);
      await editing.getByRole('button', { name: 'Cancel' }).click();
      await deletePreset(request, maker, preset);

      // The server forgets the client and every token, so the next use cannot renew the sign-in.
      const counted = await request.get(`${OAUTH_MCP_URL}/_control/counters`);
      const { registrations } = (await counted.json()) as {
        registrations: { client_id: string }[];
      };
      await control(request, 'forget-client', { client_id: registrations.at(-1)?.client_id });
      await control(request, 'expire-access-tokens', {});
      await expect(echo()).rejects.toThrow('is in error: the sign-in could not be renewed');

      await page.reload();
      const yours = card(page, 'Your connection');
      await expect(yours).toContainText('Error');
      await expect(yours).toContainText('the sign-in could not be renewed');
      await yours.getByRole('button', { name: 'Reconnect' }).click();
      const again = page.getByRole('dialog', { name: `Reconnect ${service}` });
      await expect(again).toContainText(`You will sign in at ${OAUTH_MCP_URL} in a new window.`);
      await signIn(page, again);
      await expect(again).toBeHidden();
      await expect(yours).not.toContainText('the sign-in could not be renewed');
      expect(await echo()).toEqual({ echoed: payload });
    },
  );

  test('what a new connector lacks, and what the server refuses of it, stands under its field', async ({
    page,
    request,
  }) => {
    test.slow();
    const maker = making(await createMemberSession(request, 'editor'));
    const member = await createMemberSession(request, 'editor');
    const service = `Alerts ${uniq('board')}`;
    const name = uniq('board');

    await openConnectors(page, maker);
    const dialog = await openServerStep(page);
    const next = dialog.getByRole('button', { name: 'Next' });
    const create = dialog.getByRole('button', { name: 'Create' });
    const url = dialog.getByLabel('URL', { exact: true });
    const naming = nameField(dialog);
    await expect(naming).toHaveAccessibleDescription(
      'A lower-case letter first, then lower-case letters, digits and single underscores, none at the end; at most 32. Its tools are named <name>__<tool>, within 64 characters.',
    );

    // The sign-in is looked up as the address is left.
    const release = await holdNext(page, '/api/connectors/discover');
    await url.fill(UNSERVED_MCP_URL);
    await url.press('Tab');
    await expect(dialog.getByText('Looking up the sign-in…')).toBeVisible();
    release();
    await expect(dialog.getByText(`${UNSERVED_MCP_URL} did not answer: `)).toBeVisible();
    await url.fill(UNSIGNED_URL);
    await url.press('Tab');
    await expect(
      dialog.getByText('No sign-in published. Connect with a key or no credential.'),
    ).toBeVisible();
    await expect(dialog.getByRole('radio', { name: 'Fields' })).toBeChecked();
    await expect(dialog).toContainText(
      "Secrets go in fields: each person gives their own when they connect. Values above are the maker's, the same for everyone, and read by everyone the connector is shared with.",
    );

    await url.fill('');
    await next.click();
    await expect(url).toHaveAccessibleDescription(/URL is required\.$/);
    await expect(dialog.getByLabel('Display name', { exact: true })).toHaveAccessibleDescription(
      'Display name is required.',
    );
    await expect(naming).toHaveAccessibleDescription(/Name is required\.$/);
    const first = dialog.getByRole('group', { name: 'Field 1' });
    await expect(first.getByLabel('Name', { exact: true })).toHaveValue('Authorization');
    await expect(first.getByLabel('Prefix', { exact: true })).toHaveValue('Bearer ');
    await expect(first.getByLabel('Label', { exact: true })).toHaveAccessibleDescription(
      'Label is required.',
    );
    await dialog.getByRole('button', { name: 'Remove field 1' }).click();
    await expect(dialog).toContainText('Add a field, or choose another credential.');
    await dialog.getByRole('button', { name: 'Authorization: <value>', exact: true }).click();
    await expect(first.getByLabel('Name', { exact: true })).toHaveValue('Authorization');
    await expect(first.getByLabel('Prefix', { exact: true })).toHaveValue('');
    await dialog
      .getByRole('button', { name: 'Authorization: Bearer <value>', exact: true })
      .click();
    await expect(
      dialog.getByRole('group', { name: 'Field 2' }).getByLabel('Prefix', { exact: true }),
    ).toHaveValue('Bearer ');

    // The server reads the name first, then the sign-in, then whom it is shared with.
    await url.fill(UNSIGNED_URL);
    await dialog.getByLabel('Display name', { exact: true }).fill(service);
    await naming.fill('Board');
    await dialog.getByRole('radio', { name: 'Sign in (OAuth)' }).click();
    await next.click();
    await dialog.getByRole('radio', { name: 'Named people' }).click();
    await expect(dialog).toContainText(
      "Only an administrator can list people. Type each person's id.",
    );
    await expect(create).toBeDisabled();
    const nobody = uniq('nobody');
    await typePerson(dialog, nobody);
    await create.click();
    await expect(naming).toHaveAccessibleDescription(/connector name Board must match \S+$/);
    await naming.fill(WIDGETS.connector);
    await next.click();
    await create.click();
    await expect(naming).toHaveAccessibleDescription(
      new RegExp(`${WIDGETS.connector} is taken by connector ${WIDGETS.connector}`),
    );
    await naming.fill(name);
    await next.click();
    await create.click();
    await expect(url).toHaveAccessibleDescription(
      /publishes no sign-in: connect it with fields or with no credential$/,
    );
    await dialog.getByRole('radio', { name: 'No credential' }).click();
    await next.click();
    await create.click();
    await expect(
      dialog.getByRole('alert').filter({ hasText: `principal ${nobody} does not exist` }),
    ).toBeVisible();
    await dialog.getByRole('button', { name: `Remove person ${nobody}` }).click();
    const person = await principalId(request, member);
    await typePerson(dialog, person);
    await create.click();
    await dialog.getByRole('button', { name: 'Skip for now' }).click();
    await expect(dialog).toBeHidden();

    await connectorRow(page, service).getByRole('link', { name: service, exact: true }).click();
    await expect(fact(card(page, 'About'), 'Reach')).toHaveText(person);
  });

  test('a connector of fields asks each person for theirs, and keeps the plain ones over a reconnect', async ({
    page,
    request,
  }) => {
    test.slow();
    const maker = making(await createMemberSession(request, 'editor'));
    const service = `Alerts ${uniq('board')}`;
    const board = uniq('board');

    await openConnectors(page, maker);
    const dialog = await openServerStep(page);
    await dialog.getByLabel('URL', { exact: true }).fill(UNSERVED_MCP_URL);
    await dialog.getByLabel('Display name', { exact: true }).fill(service);
    await dialog.getByRole('combobox', { name: 'Category' }).click();
    await page.getByRole('option', { name: 'Data', exact: true }).click();
    const field = (place: number): Locator =>
      dialog.getByRole('group', { name: `Field ${String(place)}` });
    await field(1).getByLabel('Label', { exact: true }).fill('Key');
    await dialog.getByRole('button', { name: 'Add field' }).click();
    await field(2).getByLabel('Name', { exact: true }).fill('X-Board');
    await field(2).getByLabel('Label', { exact: true }).fill('Board');
    await field(2).getByRole('checkbox', { name: 'Secret' }).click();
    await dialog.getByRole('button', { name: 'Add field' }).click();
    await field(3).getByLabel('Name', { exact: true }).fill('X-Note');
    await field(3).getByLabel('Label', { exact: true }).fill('Note');
    await field(3).getByRole('checkbox', { name: 'Secret' }).click();
    await field(3).getByRole('checkbox', { name: 'Required' }).click();
    await dialog.getByRole('button', { name: 'Next' }).click();
    await dialog.getByRole('button', { name: 'Create' }).click();

    // The dialog goes on to connect it.
    const connect = dialog.getByRole('button', { name: 'Connect', exact: true });
    await expect(dialog.getByText('Bearer', { exact: true })).toBeVisible();
    await connect.click();
    await expect(dialog).toContainText('Key is required.');
    await expect(dialog).toContainText('Board is required.');
    await expect(dialog.getByLabel('Note (optional)', { exact: true })).toBeVisible();
    await dialog.getByLabel('Key', { exact: true }).fill(uniq('value'));
    await dialog.getByLabel('Board', { exact: true }).fill(board);
    await connect.click();
    await expect(dialog).toBeHidden({ timeout: 60_000 });
    const row = connectorRow(page, service);
    await expect(accountCell(row)).toHaveText('Connected');
    const category = page
      .getByRole('group', { name: 'Filter connectors' })
      .getByRole('combobox', { name: 'Category' });
    await searchAndPick(page, category, 'Search categories', 'data', 'Data');
    await expect(row).toBeVisible();

    await row.getByRole('link', { name: service, exact: true }).click();
    const about = card(page, 'About');
    await expect(fact(about, 'Credential').locator('div')).toHaveText([
      'Key · Authorization · secret · required · Bearer',
      'Board · X-Board · plain · required',
      'Note · X-Note · plain · optional',
    ]);
    await expect(fact(about, 'Headers')).toHaveText('None');
    await expect(fact(about, 'Reach')).toHaveText('Only you');
    const yours = card(page, 'Your connection');
    await expect(fact(yours, 'Board')).toHaveText(board);
    await yours.getByRole('button', { name: 'Reconnect' }).click();
    const again = page.getByRole('dialog', { name: `Reconnect ${service}` });
    await expect(again.getByLabel('Board', { exact: true })).toHaveValue(board);
    await expect(again.getByLabel('Key', { exact: true })).toHaveValue('');
    await again.getByLabel('Key', { exact: true }).fill(uniq('value'));
    await again.getByRole('button', { name: 'Reconnect' }).click();
    await expect(again).toBeHidden({ timeout: 60_000 });
    await expect(fact(yours, 'Credential renewed')).toHaveCount(1);
  });

  test('a rename nothing holds back lands, and its tools take the new name', async ({
    page,
    request,
  }) => {
    const maker = making(await createMemberSession(request, 'editor'));
    const service = `Alerts ${uniq('board')}`;
    const renamed = uniq('board');
    await createConnector(request, maker, service);

    await openConnectors(page, maker);
    await (await menuItem(page, service, 'Edit')).click();
    const editing = page.getByRole('dialog', { name: `Edit ${service}` });
    // The type is read behind the server, and stays what it was made.
    await editing
      .getByRole('navigation', { name: 'Edit custom connector steps' })
      .getByRole('button', { name: /^Type/ })
      .click();
    const type = editing.getByRole('radio', { name: 'MCP server by URL' });
    await expect(type).toBeChecked();
    await expect(type).toBeDisabled();
    await editing.getByRole('button', { name: 'Next' }).click();
    // An address left as it was is looked up once a sign-in is chosen for it.
    await editing.getByRole('radio', { name: 'Sign in (OAuth)' }).click();
    await expect(editing.getByText(`${UNSERVED_MCP_URL} did not answer: `)).toBeVisible();
    await editing.getByRole('radio', { name: 'No credential' }).click();
    await editing.getByRole('button', { name: 'Rename…' }).click();
    await nameField(editing).fill(renamed);
    await editing.getByRole('button', { name: 'Save', exact: true }).click();
    const confirming = page.getByRole('dialog', { name: `Save ${service}?` });
    await expect(confirming).toContainText('Its tools are renamed.');
    await confirming.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(editing).toBeHidden();
    await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
    await expect(connectorRow(page, service)).toContainText(`Tools: ${renamed}__…`);
  });

  test('a member whose limits say so shares with named people alone, and unshares', async ({
    page,
    request,
    browser,
  }) => {
    test.slow();
    const maker = making(await createMemberSession(request, 'editor'));
    const member = await createMemberSession(request, 'editor');
    const service = `Alerts ${uniq('board')}`;
    await createConnector(request, maker, service);
    const email = await emailOf(request, maker);
    const person = await principalId(request, member);

    await seedCredential(page, await provisionAdminSession(request));
    await page.goto('/members');
    const listed = page.getByTestId('member-row').filter({ hasText: email });
    const limits = page.getByRole('dialog', { name: `Limits for ${email}` });
    /** Change the member's limits by `change` and save them. */
    const limit = async (change: () => Promise<void>): Promise<void> => {
      await listed.getByRole('button', { name: 'Limits…' }).click();
      await change();
      await limits.getByRole('button', { name: 'Save' }).click();
      await expect(listed.getByText('Limits saved')).toBeVisible();
      await expect(limits).toBeHidden();
    };
    const mayShare = limits.getByRole('checkbox', { name: 'Share with everyone' });
    await limit(async () => {
      await expect(limits).toContainText(
        'Off: this person shares with named people only; what they shared with everyone before stays shared',
      );
      await expect(mayShare).toBeChecked();
      await mayShare.click();
      await expect(mayShare).not.toBeChecked();
    });

    const beside = await openConnectorsBeside(browser, maker);
    const adding = await openServerStep(beside);
    await adding.getByLabel('URL', { exact: true }).fill(UNSERVED_MCP_URL);
    await adding.getByLabel('Display name', { exact: true }).fill(service);
    await adding.getByRole('radio', { name: 'No credential' }).click();
    await adding.getByRole('button', { name: 'Next' }).click();
    const refused = async (dialog: Locator): Promise<void> => {
      const everyone = dialog.getByRole('radio', { name: 'Everyone in this deployment' });
      await expect(everyone).toHaveAttribute('aria-disabled', 'true');
      await expect(everyone).toHaveAccessibleDescription(`${email} may not share with everyone`);
    };
    await refused(adding);
    await adding.getByRole('button', { name: 'Cancel' }).click();
    await expect(adding).toBeHidden();

    await connectorRow(beside, service).getByRole('link', { name: service, exact: true }).click();
    const reach = fact(card(beside, 'About'), 'Reach');
    await expect(reach).toHaveText('Only you');
    await (await menuItem(beside, service, 'Share…')).click();
    const sharing = beside.getByRole('dialog', { name: `Share ${service}` });
    const share = sharing.getByRole('button', { name: 'Share', exact: true });
    await refused(sharing);
    await expect(sharing.getByRole('radio', { name: 'Named people' })).toBeChecked();
    await expect(sharing.getByRole('button', { name: 'Unshare' })).toHaveCount(0);
    const nobody = uniq('nobody');
    await typePerson(sharing, nobody);
    await share.click();
    await expect(sharing).toContainText(`principal ${nobody} does not exist`);
    await sharing.getByRole('button', { name: `Remove person ${nobody}` }).click();
    await typePerson(sharing, person);
    await share.click();
    await expect(sharing).toBeHidden();
    await expect(reach).toHaveText(person);

    await (await menuItem(beside, service, 'Share…')).click();
    await sharing.getByRole('button', { name: 'Unshare' }).click();
    await expect(sharing).toBeHidden();
    await expect(reach).toHaveText('Only you');

    await limit(async () => {
      await expect(mayShare).not.toBeChecked();
      await limits.getByRole('button', { name: 'Use default Share with everyone' }).click();
      await expect(mayShare).toBeChecked();
    });
    await beside.reload();
    await (await menuItem(beside, service, 'Share…')).click();
    await sharing.getByRole('radio', { name: 'Everyone in this deployment' }).click();
    await share.click();
    await expect(sharing).toBeHidden();
    await expect(reach).toHaveText('Everyone');
    await beside.context().close();
  });

  test.describe(
    'of a server that signs its callers in',
    { tag: needs('helper:oauth-mcp-server') },
    () => {
      test.afterEach(async ({ request }) => {
        // The server's switches are the stack's and outlive the test that flipped them.
        await control(request, 'set', { registration_off: false, client_id_document: false });
      });

      test('the sign-in found says which client people sign in with', async ({ page, request }) => {
        await openConnectors(page, await createMemberSession(request, 'editor'));
        /** The server's address, given to a new connector, is read as one people sign in at with `client`. */
        const readsClient = async (client: string): Promise<void> => {
          const dialog = await openServerStep(page);
          const url = dialog.getByLabel('URL', { exact: true });
          await url.fill(`${OAUTH_MCP_URL}/mcp`);
          await url.press('Tab');
          await expect(dialog).toContainText(`People sign in at ${OAUTH_MCP_URL}. ${client}`);
          // A server that gives no name before a sign-in is offered under its host's.
          await expect(dialog.getByLabel('Display name', { exact: true })).toHaveValue(
            new URL(OAUTH_MCP_URL).hostname,
          );
          await dialog.getByRole('button', { name: 'Cancel' }).click();
          await expect(dialog).toBeHidden();
        };
        await readsClient('Automatic registration');
        await control(request, 'set', { client_id_document: true });
        await readsClient("The platform's client document");
      });

      test('a client its maker registered by hand is owed until it is set, and signs people in', async ({
        page,
        request,
        browser,
      }) => {
        test.slow();
        const maker = making(await createMemberSession(request, 'editor'));
        const member = await createMemberSession(request, 'editor');
        const service = `Relay ${uniq('board')}`;
        const client = uniq('client');
        const secret = uniq('value');
        await control(request, 'set', { registration_off: true });

        await openConnectors(page, maker);
        const dialog = await openServerStep(page);
        const next = dialog.getByRole('button', { name: 'Next' });
        const url = dialog.getByLabel('URL', { exact: true });
        await url.fill(`${OAUTH_MCP_URL}/mcp`);
        await url.press('Tab');
        await expect(dialog).toContainText(
          `People sign in at ${OAUTH_MCP_URL}. Your client credentials`,
        );
        await dialog.getByLabel('Display name', { exact: true }).fill(service);
        await expect(dialog).toContainText('Leave empty for a client without a secret.');
        await dialog.getByRole('radio', { name: 'client_secret_basic' }).click();
        await next.click();
        await expect(dialog.getByLabel('Client ID', { exact: true })).toHaveAccessibleDescription(
          'A client ID is required.',
        );
        await dialog.getByLabel('Client ID', { exact: true }).fill(client);
        await next.click();
        await dialog.getByRole('radio', { name: 'Named people' }).click();
        await typePerson(dialog, await principalId(request, member));
        await dialog.getByRole('button', { name: 'Create' }).click();
        await expect(
          dialog
            .getByRole('alert')
            .filter({ hasText: 'client_secret_basic needs a client secret' }),
        ).toBeVisible();
        // With no client given it is made all the same, and owes one.
        await dialog.getByLabel('Client ID', { exact: true }).fill('');
        await dialog.getByRole('radio', { name: 'Automatic', exact: true }).click();
        await next.click();
        await dialog.getByRole('button', { name: 'Create' }).click();
        await dialog.getByRole('button', { name: 'Skip for now' }).click();
        await expect(dialog).toBeHidden();

        const row = connectorRow(page, service);
        const owed = 'client credentials before anyone can sign in.';
        await expect(row).toContainText(`You set ${owed}`);
        const editing = page.getByRole('dialog', { name: `Edit ${service}` });
        await row.getByRole('button', { name: `Set them… for ${service}` }).click();
        await expect(editing.getByLabel('Client ID', { exact: true })).toHaveValue('');
        await editing.getByRole('button', { name: 'Cancel' }).click();
        await expect(editing).toBeHidden();
        const beside = await openConnectorsBeside(browser, member);
        const theirs = connectorRow(beside, service);
        await expect(theirs).toContainText(`${await emailOf(request, maker)} sets ${owed}`);

        await row.getByRole('link', { name: service, exact: true }).click();
        const about = card(page, 'About');
        await expect(fact(about, 'Credential')).toContainText(`Sign in at ${OAUTH_MCP_URL}`);
        await expect(fact(about, 'Credential')).toContainText('Client credentials: not set');
        const read = await request.get('/api/connectors', { headers: apiHeaders(maker) });
        expect(read.status(), await read.text()).toBe(200);
        const { redirect_uris: callbacks, connectors } = (
          (await read.json()) as {
            data: {
              redirect_uris: string[];
              connectors: { name?: string; display_name: string }[];
            };
          }
        ).data;
        await expect(about.getByText('Redirect URL', { exact: true })).toHaveCount(
          callbacks.length,
        );
        for (const callback of callbacks) await expect(about).toContainText(callback);
        const register = (): Promise<void> =>
          control(request, 'register-by-hand', {
            client_id: client,
            secret,
            method: 'client_secret_basic',
            redirect_uris: callbacks,
          });
        await register();
        await about.getByRole('button', { name: 'Set them…' }).click();
        await editing.getByLabel('Client ID', { exact: true }).fill(client);
        await editing.getByRole('radio', { name: 'client_secret_basic' }).click();
        await editing.getByLabel('Client secret', { exact: true }).fill(secret);
        await editing.getByRole('button', { name: 'Save', exact: true }).click();
        await expect(editing).toBeHidden();
        await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
        await expect(fact(about, 'Credential')).toContainText('Client credentials: set');
        await about.getByRole('button', { name: 'Set them…' }).click();
        await expect(editing).toContainText(
          `Client ${client} · Authentication: client_secret_basic. Fill the fields below to replace it; left empty, they leave it.`,
        );
        await expect(editing.getByLabel('Client ID', { exact: true })).toHaveValue('');
        await editing.getByRole('button', { name: 'Cancel' }).click();

        await card(page, 'Your connection')
          .getByRole('button', { name: 'Connect', exact: true })
          .click();
        const connecting = page.getByRole('dialog', { name: `Connect ${service}` });
        await signIn(page, connecting);
        await expect(connecting).toBeHidden();
        await expect(card(page, 'Your connection')).toContainText('Connected');
        await beside.reload();
        await expect(theirs).toBeVisible();
        await expect(theirs).not.toContainText(owed);
        await beside.context().close();

        // A client its maker sets may come back: a use it fails tries again for a while, then the
        // sign-in reads expired.
        const name = connectors.find(({ display_name: shown }) => shown === service)?.name ?? '';
        const echo = `${name}__echo`;
        const payload = uniq('payload');
        await expect(async () => {
          expect(await runToolAsync(request, echo, { payload }, maker)).toEqual({
            echoed: payload,
          });
        }).toPass({ timeout: 60_000 });
        await control(request, 'forget-client', { client_id: client });
        await control(request, 'expire-access-tokens', {});
        await submitToolRun(request, echo, { payload }, maker);
        await expect(async () => {
          await page.goto('/connectors');
          await expect(accountCell(row)).toContainText('Expired', { timeout: 2_000 });
        }).toPass({ timeout: 90_000 });
        await expect(accountCell(row)).toContainText('the sign-in could not be renewed now: ');
        await register();
        await row.getByRole('button', { name: `Reconnect ${service}` }).click();
        const again = page.getByRole('dialog', { name: `Reconnect ${service}` });
        await expect(again.getByText('Expired', { exact: true })).toBeVisible();
        await signIn(page, again);
        await expect(again).toBeHidden();
        await expect(accountCell(row)).toHaveText('Connected');
      });

      test('a tool a preset uses stays offered, one left out is told so, and a preset brings its connector along', async ({
        page,
        request,
        browser,
      }) => {
        test.slow();
        const maker = making(await provisionAdminSession(request));
        const sharee = await createMemberSession(request, 'editor');
        const guided = await createMemberSession(request, 'editor');
        const board = uniq('board');
        const service = `Relay ${board}`;
        const name = `relay_${board}`;
        const connector = await createRelay(page, request, maker, service, name);
        const tool = (screen: Page, served: string): Locator =>
          card(screen, 'Tools')
            .getByRole('listitem')
            .filter({ hasText: `${name}__${served}` });

        const preset = uniq('preset');
        await createPreset(request, maker, preset, `${name}__echo`, uniq('payload'));
        await send(request, maker, `/api/presets/${preset}/share`, {
          with: [await principalId(request, guided)],
        });
        await page.reload();
        await expect(card(page, 'Tools')).toContainText(
          'Unchecked tools are not offered to any agent.',
        );
        const echo = tool(page, 'echo').getByRole('checkbox', { name: 'Offered' });
        await pick(page, () => echo.click(), 409);
        await expect(tool(page, 'echo').getByRole('alert')).toContainText(preset);
        await expect(echo).toBeChecked();
        await pick(
          page,
          () => tool(page, 'ping').getByRole('checkbox', { name: 'Offered' }).click(),
          200,
        );

        // An administrator picks whom it is shared with from the people there are.
        await (await menuItem(page, service, 'Share…')).click();
        const sharing = page.getByRole('dialog', { name: `Share ${service}` });
        await sharing.getByRole('radio', { name: 'Named people' }).click();
        const person = await principalId(request, sharee);
        const email = await emailOf(request, sharee);
        await searchAndPick(
          page,
          sharing.getByRole('combobox', { name: 'Add a person' }),
          'Search people',
          person,
          `${email} (${person})`,
        );
        await expect(sharing.getByRole('list', { name: 'People to share with' })).toContainText(
          email,
        );
        await sharing.getByRole('button', { name: 'Share', exact: true }).click();
        await expect(sharing).toBeHidden();
        await expect(fact(card(page, 'About'), 'Reach')).toHaveText(email);

        const beside = await openConnectorsBeside(browser, sharee);
        await beside.goto(`/connectors/${connector}`);
        await expect(tool(beside, 'ping')).toContainText('— not offered');
        await expect(tool(beside, 'echo')).not.toContainText('— not offered');
        await expect(card(beside, 'Tools').getByRole('checkbox')).toHaveCount(0);
        await expect(fact(card(beside, 'About'), 'Reach')).toHaveText(person);

        const through = await openConnectorsBeside(browser, guided);
        await through.goto(`/connectors/${connector}`);
        await expect(through.getByText('Reached through a thing shared with you.')).toBeVisible();
        await expect(card(through, 'Your connection')).toBeVisible();
        await expect(card(through, 'Shared connection')).toContainText('No shared connection.');
        for (const title of ['Tools', 'About', 'Danger zone']) {
          await expect(card(through, title)).toHaveCount(0);
        }
        await beside.context().close();
        await through.context().close();

        // An agent is given the tools offered; a worker may still be dropping the one left out.
        const options = page.getByRole('option');
        await expect(async () => {
          await page.goto('/agents?create=true');
          await page.getByRole('combobox', { name: 'Add a tool', exact: true }).click();
          await page
            .getByRole('combobox', { name: 'Search tools', exact: true })
            .fill(`${name}__`, { timeout: 5_000 });
          await expect(options).toHaveCount(1);
          await expect(options).toHaveAccessibleName(toolOptionName(`${name}__echo`));
        }).toPass({ timeout: 60_000 });
      });

      test("an account's removal deletes what others use of it, once that is read and chosen", async ({
        page,
        request,
        browser,
      }) => {
        test.slow();
        const leaver = making(await createMemberSession(request, 'editor'));
        const member = await createMemberSession(request, 'editor');
        const board = uniq('board');
        const service = `Relay ${board}`;
        const name = `relay_${board}`;
        const theirs = await openConnectorsBeside(browser, leaver);
        const connector = await createRelay(theirs, request, leaver, service, name);
        await theirs.context().close();
        await shareConnector(request, leaver, connector, [await principalId(request, member)]);
        await createPreset(request, member, uniq('preset'), `${name}__echo`, uniq('payload'));

        await seedCredential(page, await provisionAdminSession(request));
        const { row, removing } = await openRemoval(page, await emailOf(request, leaver));
        await expect(removing.getByRole('list', { name: 'Used by others' })).toContainText(
          `connector ${connector} — `,
        );
        await removing
          .getByRole('radio', {
            name: 'Delete them — Everything that uses them fails from now on.',
          })
          .click();
        await finishRemoval(page, removing, row);
        ended(leaver);

        const beside = await openConnectorsBeside(browser, member);
        await expect(connectorRow(beside, WIDGETS.service)).toBeVisible();
        await expect(connectorRow(beside, service)).toHaveCount(0);
        await beside.context().close();
      });
    },
  );

  test("an account's removal hands what it keeps to the administrator, its sharing unchanged", async ({
    page,
    request,
    browser,
  }) => {
    const admin = making(await provisionAdminSession(request));
    const leaver = making(await createMemberSession(request, 'editor'));
    const member = await createMemberSession(request, 'editor');
    const service = `Alerts ${uniq('board')}`;
    await createConnector(request, leaver, service, {
      with: [await principalId(request, member)],
    });

    await seedCredential(page, admin);
    const { row, removing } = await openRemoval(page, await emailOf(request, leaver));
    await expect(removing).toContainText('Nothing of theirs is used by others.');
    await removing.getByRole('radio', { name: 'Keep them as mine' }).click();
    await finishRemoval(page, removing, row);
    ended(leaver);

    await openConnectors(page, admin);
    await expect(connectorRow(page, service)).toContainText('Custom · yours');
    const beside = await openConnectorsBeside(browser, member);
    await expect(connectorRow(beside, service)).toContainText(
      `Custom · ${await emailOf(request, admin)}`,
    );
    await beside.context().close();
  });

  test("a service principal's removal reads what it owns and hands what is kept to the administrator", async ({
    page,
    request,
  }) => {
    const admin = making(await provisionAdminSession(request));
    const name = uniq('relay');
    const created = await request.post('/api/auth/principals', {
      headers: apiHeaders(admin),
      data: { kind: 'service', display_name: name, role: 'editor' },
    });
    expect(created.status(), await created.text()).toBe(200);
    const { user_id: principal } = ((await created.json()) as { data: { user_id: string } }).data;
    const key = making(
      await mintKey(request, { userId: uniq('relay_key'), ownerUserId: principal }),
    );
    const service = `Alerts ${uniq('board')}`;
    await createConnector(request, key, service);

    await seedCredential(page, admin);
    await page.goto('/settings');
    await page.getByRole('tab', { name: 'Service principals' }).click();
    const row = page
      .getByRole('row')
      .filter({ has: page.getByRole('rowheader', { name, exact: true }) });
    await expect(row).toContainText(principal);
    await (await menuItem(page, name, 'Remove…')).click();
    const removing = page.getByRole('dialog', { name: `Remove ${name}?` });
    await expectEndRead(removing);
    await expect(removing).toContainText('Nothing of theirs is used by others.');
    await removing.getByRole('radio', { name: 'Keep them as mine' }).click();
    await removing.getByRole('button', { name: 'Remove', exact: true }).click();
    await expect(removing).toBeHidden({ timeout: 60_000 });
    await expect(row).toHaveCount(0);
    ended(key);

    await openConnectors(page, admin);
    await expect(connectorRow(page, service)).toContainText('Custom · yours');
  });

  test('the Manifest page shows the servers connectors mount beside its entries', async ({
    page,
    request,
    browser,
  }) => {
    test.slow();
    const admin = making(await provisionAdminSession(request));
    const service = `Alerts ${uniq('board')}`;
    await createConnector(request, admin, service);
    const preserved = await request.get('/api/manifest/preserved', { headers: apiHeaders() });
    expect(preserved.status(), await preserved.text()).toBe(200);
    const { mcp } = ((await preserved.json()) as { data: { mcp: unknown[] } }).data;
    /** Make `entries` the manifest's MCP entries, on every worker. */
    const write = async (entries: readonly unknown[]): Promise<void> => {
      await waitForReloadSettle(request);
      const written = await postConfig(request, '/api/mcp-config', { mcp: entries });
      expect(written.status(), await written.text()).toBe(200);
      await waitForReloadSettle(request);
    };

    try {
      await write([
        ...mcp,
        {
          title: uniq('relay'),
          config: { url: UNSERVED_MCP_URL },
          managed: { connector_id: WIDGETS.connector },
        },
      ]);
      await seedCredential(page, admin);
      await page.goto('/manifest');
      const servers = page.getByRole('region', { name: 'MCP servers', exact: true });
      await expect(servers).toContainText(
        'A server for yourself or your team is a custom connector.',
      );
      await expect(servers.getByText(`Uses connector ${WIDGETS.service}`)).toBeVisible();
      const mounted = (shown: string): Locator =>
        servers
          .getByRole('group')
          .filter({ has: page.getByRole('link', { name: `Connector ${shown}`, exact: true }) });
      await expect(mounted(WIDGETS.service)).toContainText(WIDGETS.connector);
      await expect(mounted(service)).toBeVisible();
      // Its maker picks its tools on the connector's own page.
      await expect(mounted(service).getByRole('button')).toHaveCount(0);
      await mounted(service).getByRole('link').click();
      await expect(page.getByRole('heading', { name: service, level: 1 })).toBeVisible();

      // Whoever is no administrator reads the same servers and picks nothing of them.
      const beside = await openConnectorsBeside(
        browser,
        await createMemberSession(request, 'editor'),
      );
      await beside.goto('/manifest');
      const read = beside
        .getByRole('region', { name: 'MCP servers', exact: true })
        .getByRole('group')
        .filter({
          has: beside.getByRole('link', { name: `Connector ${WIDGETS.service}`, exact: true }),
        });
      await expect(read).toContainText(WIDGETS.connector);
      await expect(read.getByRole('button')).toHaveCount(0);
      await beside.context().close();

      await page.goto('/manifest');
      await servers.getByRole('link', { name: 'custom connector', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Connectors', level: 1 })).toBeVisible();
    } finally {
      await write(mcp);
    }
  });

  test('with no tool to schedule, the schedule dialog says what lets one be', async ({
    page,
    request,
  }) => {
    await seedCredential(page, await createMemberSession(request, 'editor'));
    await page.goto('/scheduling');
    await page.getByRole('button', { name: 'Add schedule' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add schedule' });
    await expect(dialog).toContainText('No tool can be scheduled.');
    await expect(dialog).toContainText(
      'A tool can be scheduled once it carries the schedule_task extension: set it under Edit extension sets on the Tools page.',
    );
  });
});
