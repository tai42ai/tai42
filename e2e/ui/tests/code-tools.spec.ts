/**
 * Code tools on the screens, over the real stack, whose sandbox provider runs each as a process of
 * its owner's session.
 *
 * A member writes Python in the add dialog, which says what is wrong with it beside the field it
 * concerns and starts it before it is made. Its page holds the code and what the code is given, for
 * its owner and for whoever it is shared with, and connecting says whose code it is. An edit starts
 * the code again only where it changes what runs. The tools it serves are picked and run under
 * their served names, a call the code makes of the platform stands on both runs, and an
 * administrator who takes the tool over runs it at once, under a key of their own.
 */
import { expect, type APIRequestContext, type Locator, type Page } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import { FETCH_STREAMS_TAG } from './engine-tags';
import {
  accountCell,
  API_KEY,
  apiHeaders,
  awaitMutation,
  card,
  connectorRow,
  createMemberSession,
  endThingsOf,
  fact,
  holdNext,
  menuItem,
  mintKey,
  openConnector,
  openConnectors,
  openConnectorsBeside,
  principalId,
  revokeKey,
  seedCredential,
  setDeploymentSettings,
  uniq,
} from './helpers';
import { toolOptionName } from './pickers';
import { test } from './test';

const declared = needs(
  'kind:connectors',
  'kind:identity',
  'kind:accounts',
  'kind:tool_runs',
  'mutable',
  'package-runners',
  'probe-tools',
  'setting:fixture-connector',
  'setting:sandbox',
);

test.describe('', { tag: declared }, () => {
  const TYPE = {
    id: 'code-python',
    label: 'Code tool (Python)',
    description:
      'Python functions you write here. The platform runs them in your sandbox with your own ' +
      'accounts and serves them to agents as tools.',
  };
  const HELP = {
    code:
      'Every top-level function whose name does not start with _ becomes a tool: its type hints ' +
      'are the input, its docstring the description, its return hint the result. Tools are ' +
      'served as <connector name>__<function>.',
    packages:
      'One per line, pinned: httpx==0.28.1. Saving fixes every version they need; your sandbox ' +
      'fetches them at the first start.',
    connections:
      'Your own account at each is given to your code on every call, whoever calls; nobody ' +
      'else\'s ever is. Read it as connections["<connector id>"].',
    variables:
      "Variables you may use, given to your code on every call, whoever calls; a caller's never " +
      'are. Read one as variables["<name>"].',
  };
  const aboutLine = (owner: string): string =>
    `Runs in ${owner}'s sandbox, whoever calls it, beside everything else they run under its ` +
    'sandbox profile; files it writes stay there. Its calls into the platform run as their key; ' +
    "what those answer is part of each caller's run.";
  const connectLine = (owner: string): string =>
    `This tool is ${owner}'s code. It runs in their sandbox with their own accounts and, where ` +
    "it calls the platform, as their key; you give it nothing but each call's arguments, and " +
    'your run shows what those calls answered.';
  const NO_CREDENTIAL = 'takes no credential. Connecting lets your agents use its tools.';

  /** The provider runs a server on its host: the image is a name, which it never pulls. */
  const IMAGE = `registry.e2e.test/command@sha256:${'0'.repeat(64)}`;
  /** The fixture connector a tool is given. */
  const WIDGETS = { connector: 'e2e_widgets', service: 'E2E Widgets' };
  /** How long a first start may take, which fetches what the code runs on. */
  const FIRST_START_MS = 120_000;

  /** A tool that reads a variable, calls the platform and fails on request. */
  const RELAY = [
    'from tai42_code_tool import call, variables',
    '',
    '',
    'def relay(text: str) -> str:',
    '    """Send a text through the platform."""',
    "    return f\"{variables['RELAY_REGION']}: {call('e2e_echo', payload=text)}\"",
    '',
    '',
    'def refuse(text: str) -> str:',
    '    """Fail with a text."""',
    '    raise ValueError(text)',
    '',
  ].join('\n');
  /** A tool that calls the platform alone. */
  const ECHO = [
    'from tai42_code_tool import call',
    '',
    '',
    'def echo(text: str) -> str:',
    '    """Send a text through the platform."""',
    '    return call("e2e_echo", payload=text)',
    '',
  ].join('\n');

  interface CodeTool {
    readonly id: string;
    readonly name: string;
    readonly display_name: string;
    readonly source: { readonly owner_display_name: string };
  }

  /** The connectors the administrator holds, the keys tools run as, and the members of a test. */
  const made: string[] = [];
  const minted: string[] = [];
  const members: string[] = [];

  test.beforeEach(async ({ request }) => {
    await setDeploymentSettings(request, { CONNECTORS_COMMAND_IMAGE: IMAGE });
  });

  test.afterEach(async ({ request }) => {
    for (const id of made.splice(0)) {
      const deleted = await request.delete(`/api/connectors/${id}`, { headers: apiHeaders() });
      expect(deleted.status(), await deleted.text()).toBe(200);
    }
    for (const member of members.splice(0)) await endThingsOf(request, member);
    for (const key of minted.splice(0)) await revokeKey(request, key);
    await setDeploymentSettings(request, { CONNECTORS_COMMAND_IMAGE: '' });
  });

  /** A new member of the role `role`, whose things end with the test. */
  async function member(request: APIRequestContext, role: 'editor' | 'viewer'): Promise<string> {
    const session = await createMemberSession(request, role);
    members.push(session);
    return session;
  }

  /** A new key of `owner`'s, the administrator's by default; its id. */
  async function keyOf(request: APIRequestContext, owner?: string): Promise<string> {
    const id = uniq('relay-key');
    await mintKey(request, {
      userId: id,
      description: 'runs a code tool',
      ...(owner === undefined ? {} : { ownerUserId: await principalId(request, owner) }),
    });
    minted.push(id);
    return id;
  }

  /** A code tool of `key`'s holder. */
  async function createTool(
    request: APIRequestContext,
    key: string,
    definition: Readonly<Record<string, unknown>>,
    fields: Readonly<Record<string, unknown>> = {},
  ): Promise<CodeTool> {
    const name = uniq('board');
    const created = await request.post('/api/connectors', {
      headers: apiHeaders(key),
      data: {
        name,
        display_name: `Relay ${name}`,
        type: TYPE.id,
        definition,
        credential: { kind: 'none' },
        ...fields,
      },
      timeout: FIRST_START_MS,
    });
    expect(created.status(), await created.text()).toBe(201);
    const { data } = (await created.json()) as { data: CodeTool };
    if (key === API_KEY) made.push(data.id);
    return data;
  }

  async function connect(request: APIRequestContext, key: string, tool: CodeTool): Promise<void> {
    const connected = await request.post('/api/connections/start', {
      headers: apiHeaders(key),
      data: { connector_id: tool.id, way: 'connect', fields: {} },
    });
    expect(connected.status(), await connected.text()).toBe(200);
  }

  /** Open the add dialog as the administrator, on its types. */
  async function openAdd(page: Page): Promise<Locator> {
    await openConnectors(page, API_KEY);
    await page.getByRole('button', { name: 'Add custom connector' }).click();
    return page.getByRole('dialog', { name: 'Add custom connector' });
  }

  /** The dialog's controls of a tool's four fields. */
  const fieldsOf = (dialog: Locator) => ({
    code: dialog.getByRole('textbox', { name: 'Code', exact: true }),
    packages: dialog.getByRole('textbox', { name: 'Packages (optional)', exact: true }),
    connections: dialog.getByRole('group', { name: 'Connections (optional)' }),
    variables: dialog.getByRole('group', { name: 'Variables (optional)' }),
  });

  const next = (dialog: Locator): Promise<void> =>
    dialog.getByRole('button', { name: 'Next', exact: true }).click();

  const starting = (dialog: Locator, service: string): Locator =>
    dialog.getByRole('status').filter({ hasText: `Starting ${service}…` });

  /** Connect in the open `dialog`. */
  async function connectIn(page: Page, dialog: Locator): Promise<void> {
    const answered = awaitMutation(
      page,
      (r) => new URL(r.url()).pathname === '/api/connections/start',
    );
    await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
    const answer = await answered;
    expect(answer.status(), await answer.text()).toBe(200);
    await expect(dialog).toBeHidden();
  }

  /** Open the edit of `service` from its row of the open list, its record read. */
  async function openEdit(page: Page, service: string): Promise<Locator> {
    await (await menuItem(page, service, 'Edit')).click();
    const dialog = page.getByRole('dialog', { name: `Edit ${service}` });
    await expect(fieldsOf(dialog).code).toBeVisible();
    return dialog;
  }

  /** Run `tool` on `text` in the background from its page, to the end `outcome`; the run's detail. */
  async function runOnScreen(
    page: Page,
    tool: string,
    text: string,
    outcome: 'Succeeded' | 'Failed',
  ): Promise<Locator> {
    const argument = page.getByRole('textbox', { name: 'text' });
    // A worker may still be binding a tool just listed.
    await expect(async () => {
      await page.goto(`/tools?tool=${tool}`);
      await expect(argument).toBeVisible({ timeout: 5_000 });
    }).toPass({ timeout: 60_000 });
    await argument.fill(text);
    await page.getByRole('button', { name: 'Run in background' }).click();
    const detail = page.getByTestId('tool-run-detail');
    await expect(detail.getByText(outcome, { exact: true })).toBeVisible({
      timeout: FIRST_START_MS,
    });
    return detail;
  }

  test('the type says why it cannot be picked, and what it is once it can', async ({
    page,
    request,
  }) => {
    test.slow();
    await setDeploymentSettings(request, { CONNECTORS_COMMAND_IMAGE: '' });
    const dialog = await openAdd(page);
    const type = dialog
      .getByRole('radiogroup', { name: 'Type' })
      .getByRole('radio', { name: TYPE.label, exact: true });
    await expect(type).toBeDisabled();
    await expect(type).toHaveAccessibleDescription(
      /The deployment runs no command servers: CONNECTORS_COMMAND_IMAGE is not set\./,
    );

    await setDeploymentSettings(request, { CONNECTORS_COMMAND_IMAGE: IMAGE });
    await openAdd(page);
    await expect(type).toBeEnabled();
    await expect(type).toHaveAccessibleDescription(TYPE.description);
  });

  for (const scheme of ['light', 'dark'] as const) {
    test.describe(`in the ${scheme} theme`, () => {
      test.use({ colorScheme: scheme });

      test('a tool is written, refused, mended and connected, and its page holds what it is', async ({
        page,
        request,
      }) => {
        test.slow();
        const service = uniq('Board');
        const relayKey = await keyOf(request);
        const reads = ({ pathname }: URL): boolean => pathname === '/api/variables';
        await page.route(reads, (route) =>
          route.fulfill({ status: 500, json: { error: 'the store is down' } }),
        );
        const dialog = await openAdd(page);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        await dialog.getByRole('radio', { name: TYPE.label, exact: true }).click();
        await next(dialog);

        const { code, packages, connections, variables } = fieldsOf(dialog);
        await expect(code).toHaveValue(/^def word_count\(text: str\) -> dict\[str, int\]:/);
        for (const help of Object.values(HELP)) await expect(dialog).toContainText(help);
        await expect(dialog).toContainText(
          "Values above are the maker's, the same for everyone, and read by everyone the connector is shared with.",
        );
        await expect(variables.getByRole('alert')).toContainText('the store is down');
        await page.unroute(reads);
        await page.route(reads, (route) => route.fulfill({ json: { data: { items: [] } } }));
        await variables.getByRole('button', { name: 'Retry' }).click();
        await expect(variables.getByText('None', { exact: true })).toBeVisible();
        await page.unroute(reads);

        await openAdd(page);
        await dialog.getByRole('radio', { name: TYPE.label, exact: true }).click();
        await next(dialog);
        await connections.getByRole('checkbox', { name: WIDGETS.service, exact: true }).click();
        const picked = connections.getByTestId(`connector-id-${WIDGETS.connector}`);
        await expect(picked).toContainText(WIDGETS.connector);
        await expect(picked.getByRole('button', { name: 'Copy', exact: true })).toBeVisible();
        const secret = variables.getByRole('checkbox', { name: 'RELAY_TOKEN', exact: true });
        await expect(secret).toHaveAccessibleDescription('Secret');
        await secret.click();
        await variables.getByRole('checkbox', { name: 'RELAY_REGION', exact: true }).click();
        await expect(
          variables
            .getByTestId('variable-name-RELAY_REGION')
            .getByRole('button', { name: 'Copy', exact: true }),
        ).toBeVisible();
        const profile = dialog.getByRole('combobox', { name: 'Sandbox profile' });
        await expect(profile).toHaveText('Deployment default');
        await expect(dialog).toContainText(
          "Your tool's sandbox runs with these limits, whoever calls it.",
        );
        await profile.click();
        await page.getByRole('option', { name: /^relay-room — / }).click();
        const runsAs = dialog.getByRole('combobox', { name: 'Runs as' });
        await expect(runsAs).toHaveText('None');
        await expect(dialog).toContainText('The key this connector fires as; one of your keys.');
        await runsAs.click();
        await page.getByRole('option', { name: new RegExp(`^${relayKey} — `) }).click();
        await expect(dialog.getByRole('radio', { name: 'No credential' })).toBeChecked();
        await dialog.getByLabel('Display name', { exact: true }).fill(service);
        const name = await dialog.getByLabel('Name', { exact: true }).first().inputValue();

        const example = await code.inputValue();
        await code.fill('');
        await next(dialog);
        await expect(dialog.getByText('Code is required.')).toBeVisible();

        // What is wrong with a package is said under it, back on its step.
        await code.fill('raise RuntimeError("the board is closed")\n');
        await packages.fill('six');
        await next(dialog);
        const create = dialog.getByRole('button', { name: 'Create', exact: true });
        await expect(dialog.getByRole('radio', { name: 'Only me' })).toBeChecked();
        await create.click();
        await expect(packages).toHaveAccessibleDescription(
          new RegExp(`connector ${name}: package six must be pinned as name==version`),
        );
        await expect(packages).toHaveAttribute('aria-invalid', 'true');

        await packages.fill('six==1.17.0');
        await next(dialog);
        await create.click();
        const refused = dialog.getByRole('alert').filter({ hasText: `${service} did not start:` });
        await expect(refused.locator('code')).toContainText(
          'RuntimeError: the board is closed (tool.py line 1)',
          { timeout: FIRST_START_MS },
        );

        await dialog
          .getByRole('navigation', { name: 'Add custom connector steps' })
          .getByRole('button', { name: /^Server/ })
          .click();
        const long = `count_${'x'.repeat(60)}`;
        const mended = `${example}\n\ndef ${long}() -> int:\n    return 0\n`;
        await code.fill(mended);
        await next(dialog);
        const answered = awaitMutation(
          page,
          (r) => new URL(r.url()).pathname === '/api/connectors' && r.request().method() === 'POST',
        );
        const release = await holdNext(page, '/api/connectors');
        await create.click();
        await expect(starting(dialog, service)).toBeVisible();
        release();
        const answer = await answered;
        expect(answer.status(), await answer.text()).toBe(201);
        const { data: tool } = (await answer.json()) as { data: CodeTool };
        made.push(tool.id);
        const owner = tool.source.owner_display_name;
        await expect(dialog).toContainText(`${service} ${NO_CREDENTIAL}`);
        await expect(dialog).toContainText(connectLine(owner));
        await expect(dialog.getByRole('button', { name: 'Skip for now' })).toBeVisible();
        await connectIn(page, dialog);

        const row = connectorRow(page, service);
        await expect(row).toContainText('Custom · yours');
        await expect(row).toContainText(`Tools: ${name}__…`);
        await expect(accountCell(row)).toContainText('Connected');

        await openConnector(page, API_KEY, tool.id);
        const about = card(page, 'About');
        await expect(fact(about, 'Type')).toHaveText(TYPE.label);
        await expect(fact(about, 'Name')).toContainText(`Tools are named ${name}__<tool>.`);
        await expect(fact(about, 'Code')).toContainText(`def ${long}() -> int:`);
        await expect(fact(about, 'Code').getByRole('button', { name: 'Copy code' })).toBeVisible();
        await expect(fact(about, 'Packages').getByRole('listitem')).toHaveText(['six==1.17.0']);
        const accounts = fact(about, 'Connections');
        await expect(accounts).toContainText(`Calls use ${owner}'s own accounts at these.`);
        await expect(accounts.getByRole('listitem')).toHaveText([
          `${WIDGETS.service} ${WIDGETS.connector}`,
        ]);
        const values = fact(about, 'Variables');
        await expect(values).toContainText(`Calls read these as ${owner}'s values.`);
        await expect(values.getByRole('listitem')).toHaveCount(2);
        await expect(
          values.getByRole('listitem').filter({ hasText: /^RELAY_TOKEN\s*Secret$/ }),
        ).toHaveCount(1);
        await expect(about).toContainText(
          "These values are the maker's and the same for everyone who connects.",
        );
        await expect(about).toContainText(aboutLine(owner));
        await expect(fact(about, 'Credential')).toHaveText('No credential');
        await expect(fact(about, 'Sandbox profile')).toHaveText('relay-room');
        await expect(fact(about, 'Runs as')).toHaveText(relayKey);
        await expect(fact(about, 'Reach')).toHaveText('Only you');
        await expect(fact(about, 'Owner')).toHaveText(owner);

        const tools = card(page, 'Tools').getByRole('listitem');
        await expect(tools).toHaveCount(2);
        await expect(
          tools.filter({ hasText: `— skipped: ${name}__${long} is longer than 64 characters` }),
        ).toHaveCount(1);
        await expect(
          tools
            .filter({ has: page.getByText(`${name}__word_count`, { exact: true }) })
            .getByRole('checkbox', { name: 'Offered' }),
        ).toBeChecked();
      });

      test('whoever it is shared with reads it whole and whose code it is, and changes nothing', async ({
        page,
        request,
        browser,
      }) => {
        test.slow();
        const [editor, viewer] = [await member(request, 'editor'), await member(request, 'viewer')];
        const tool = await createTool(
          request,
          API_KEY,
          { code: RELAY, variables: ['RELAY_REGION', 'RELAY_TOKEN'] },
          { with: [await principalId(request, editor), await principalId(request, viewer)] },
        );
        const { display_name: service, name } = tool;
        const owner = tool.source.owner_display_name;

        await openConnectors(page, editor);
        await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
        const row = connectorRow(page, service);
        await expect(row).toContainText(`Custom · ${owner}`);
        await expect(accountCell(row)).toHaveText('Not connected');
        await (await menuItem(page, service, 'Details')).click();

        const about = card(page, 'About');
        await expect(fact(about, 'Code')).toContainText('def relay(text: str) -> str:');
        for (const field of ['Packages', 'Connections']) {
          await expect(fact(about, field)).toHaveText('None');
        }
        await expect(fact(about, 'Variables').getByRole('listitem')).toHaveText([
          'RELAY_REGION',
          /^RELAY_TOKEN\s*Secret$/,
        ]);
        await expect(about).toContainText(aboutLine(owner));
        await expect(fact(about, 'Sandbox profile')).toHaveCount(0);
        await expect(fact(about, 'Owner')).toHaveText(owner);
        await expect(card(page, 'Tools')).toContainText(`${name}__relay`);
        await expect(card(page, 'Tools').getByRole('checkbox')).toHaveCount(0);
        await expect(card(page, 'Danger zone')).toHaveCount(0);
        await expect(page.getByRole('button', { name: `Actions for ${service}` })).toHaveCount(0);

        await card(page, 'Your connection')
          .getByRole('button', { name: 'Connect', exact: true })
          .click();
        const dialog = page.getByRole('dialog', { name: `Connect ${service}` });
        await expect(dialog).toContainText(`${service} ${NO_CREDENTIAL}`);
        await expect(dialog).toContainText(connectLine(owner));
        await connectIn(page, dialog);
        await expect(card(page, 'Your connection')).not.toContainText('You have no connection');

        // A viewer reads the same page and connects nothing.
        const beside = await openConnectorsBeside(browser, viewer);
        await beside.goto(`/connectors/${tool.id}`);
        await expect(fact(card(beside, 'About'), 'Code')).toContainText('def relay(');
        await expect(card(beside, 'Your connection')).toContainText(
          `You have no connection for ${service}.`,
        );
        await expect(beside.getByRole('button', { name: 'Connect', exact: true })).toHaveCount(0);
        await beside.context().close();
      });
    });
  }

  test('an edit starts the code again only where it changes what runs, and a rename asks first', async ({
    page,
    request,
  }) => {
    test.slow();
    const tool = await createTool(request, API_KEY, { code: ECHO });
    const service = tool.display_name;
    const saved = page.getByText('Saved.', { exact: true });
    const path = `/api/connectors/${tool.id}`;
    /** Press Save and read the dialog while the edit is on its way, then let it land. */
    const save = async (dialog: Locator, starts: boolean): Promise<void> => {
      const release = await holdNext(page, path);
      const sent = page.waitForRequest(
        (r) => new URL(r.url()).pathname === path && r.method() === 'PUT',
      );
      const answered = awaitMutation(
        page,
        (r) => new URL(r.url()).pathname === path && r.request().method() === 'PUT',
      );
      await dialog.getByRole('button', { name: 'Save', exact: true }).click();
      await sent;
      await expect(dialog.getByRole('button', { name: /^Saving/ })).toBeVisible();
      await expect(starting(dialog, service)).toHaveCount(starts ? 1 : 0);
      release();
      const answer = await answered;
      expect(answer.status(), await answer.text()).toBe(200);
      await expect(dialog).toBeHidden();
      await expect(saved).toBeVisible();
    };

    await openConnectors(page, API_KEY);
    const given = await openEdit(page, service);
    await fieldsOf(given)
      .variables.getByRole('checkbox', { name: 'RELAY_REGION', exact: true })
      .click();
    await save(given, false);

    await page.reload();
    const rewritten = await openEdit(page, service);
    await expect(fieldsOf(rewritten).code).toHaveValue(ECHO);
    await fieldsOf(rewritten).code.fill(`${ECHO}\n\ndef ping() -> str:\n    return "pong"\n`);
    await save(rewritten, true);

    await page.reload();
    const renamed = await openEdit(page, service);
    const name = uniq('alerts');
    await renamed.getByRole('button', { name: 'Rename…' }).click();
    await renamed.getByLabel('Name', { exact: true }).first().fill(name);
    await renamed.getByRole('button', { name: 'Save', exact: true }).click();
    const confirm = page.getByRole('dialog', { name: `Save ${service}?` });
    await expect(confirm).toContainText('Its tools are renamed.');
    await confirm.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(confirm).toBeHidden({ timeout: 60_000 });
    await expect(renamed).toBeHidden();
    await expect(connectorRow(page, service)).toContainText(`Tools: ${name}__…`);

    await openConnector(page, API_KEY, tool.id);
    await expect(fact(card(page, 'About'), 'Variables').getByRole('listitem')).toHaveText([
      'RELAY_REGION',
    ]);
    const tools = card(page, 'Tools');
    for (const served of [`${name}__echo`, `${name}__ping`]) {
      await expect(tools.getByText(served, { exact: true })).toBeVisible();
    }
  });

  test('a call its code makes of the platform stands on its own run and on the one that carries it', async ({
    page,
    request,
    browser,
  }) => {
    test.slow();
    const sharee = await member(request, 'editor');
    const relayKey = await keyOf(request);
    const tool = await createTool(
      request,
      API_KEY,
      { code: RELAY, variables: ['RELAY_REGION'] },
      { runs_as: relayKey, with: [await principalId(request, sharee)] },
    );
    const owner = tool.source.owner_display_name;
    const relay = `${tool.name}__relay`;
    await connect(request, API_KEY, tool);
    await connect(request, sharee, tool);

    await seedCredential(page, API_KEY);
    await expect(await runOnScreen(page, relay, 'one', 'Succeeded')).toContainText('north: one');
    const failed = await runOnScreen(page, `${tool.name}__refuse`, 'not this time', 'Failed');
    await expect(failed).toContainText(/ValueError: not this time \(tool\.py line \d+ in refuse\)/);
    // The sharee's run is given the owner's value and calls as the owner's key.
    const beside = await openConnectorsBeside(browser, sharee);
    await expect(await runOnScreen(beside, relay, 'two', 'Succeeded')).toContainText('north: two');

    /** The rows of the open runs page that hold `text`. */
    const rows = (of: Page, text: string): Locator =>
      of.locator('[data-testid^="run-row-"]').filter({ hasText: text });
    await page.goto('/observability?tab=runs');
    const own = rows(page, relayKey);
    await expect(own).toHaveCount(2);
    for (const row of await own.all()) {
      await expect(row.getByRole('cell', { name: 'code', exact: true })).toBeVisible();
      await expect(row.getByRole('cell', { name: 'e2e_echo', exact: true })).toBeVisible();
    }
    const carrying = page
      .locator('[data-testid^="run-row-"]:not([data-testid="run-row-facts"])')
      .filter({ hasText: relay });
    await expect(carrying).toHaveCount(1);
    await carrying.getByText('1 call', { exact: true }).click();
    await expect(carrying.getByText('e2e_echo', { exact: true })).toBeVisible();
    // Its reader knows who called: only another's name is written.
    await expect(carrying.getByText(`as ${owner}`, { exact: true })).toHaveCount(0);

    await beside.goto('/observability?tab=runs');
    const theirs = rows(beside, relay);
    await expect(theirs).toHaveCount(1);
    await theirs.getByText('1 call', { exact: true }).click();
    await expect(theirs.getByText('e2e_echo', { exact: true })).toBeVisible();
    await expect(theirs.getByText(`as ${owner}`, { exact: true })).toBeVisible();
    await expect(rows(beside, relayKey)).toHaveCount(0);
    await beside.context().close();
  });

  test('an administrator who takes a tool over runs it at once, and it calls the platform once they name a key', async ({
    page,
    request,
    browser,
  }) => {
    test.slow();
    const maker = await member(request, 'editor');
    const tool = await createTool(
      request,
      maker,
      { code: ECHO, packages: ['six==1.17.0'] },
      { runs_as: await keyOf(request, maker) },
    );
    const { display_name: service } = tool;
    const echo = `${tool.name}__echo`;
    const moved = await request.post(`/api/ownership/team-things/connectors/${tool.id}/transfer`, {
      headers: apiHeaders(),
      data: {},
    });
    expect(moved.status(), await moved.text()).toBe(200);
    made.push(tool.id);

    const beside = await openConnectorsBeside(browser, maker);
    await expect(connectorRow(beside, WIDGETS.service)).toBeVisible();
    await expect(connectorRow(beside, service)).toHaveCount(0);
    await beside.context().close();

    await openConnectors(page, API_KEY);
    const row = connectorRow(page, service);
    await expect(row).toContainText('Custom · yours');
    await row.getByRole('button', { name: `Connect ${service}` }).click();
    await connectIn(page, page.getByRole('dialog', { name: `Connect ${service}` }));
    await openConnector(page, API_KEY, tool.id);
    const about = card(page, 'About');
    await expect(fact(about, 'Code')).toContainText('def echo(text: str) -> str:');
    await expect(fact(about, 'Packages')).toHaveText('six==1.17.0');
    await expect(fact(about, 'Runs as')).toHaveText('None');

    const refused = await runOnScreen(page, echo, 'one', 'Failed');
    await expect(refused).toContainText(
      "the code door's identity cannot be bound: it names no key",
    );

    const key = await keyOf(request);
    await openConnectors(page, API_KEY);
    const dialog = await openEdit(page, service);
    await dialog.getByRole('combobox', { name: 'Runs as' }).click();
    await page.getByRole('option', { name: new RegExp(`^${key} — `) }).click();
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByText('Saved.', { exact: true })).toBeVisible({ timeout: 60_000 });
    await expect(await runOnScreen(page, echo, 'two', 'Succeeded')).toContainText('two');
  });

  test.describe(
    '',
    {
      tag: [...needs('kind:sandbox', 'setting:agent-kind:e2e-fake-kind'), FETCH_STREAMS_TAG],
    },
    () => {
      /** The sessions a test opened, each with the agent it runs. */
      const opened: { readonly id: string; readonly agent: string }[] = [];

      test.afterEach(async ({ request }) => {
        for (const { id, agent } of opened.splice(0)) {
          const closed = await request.post(`/api/sessions/${id}/close`, {
            headers: apiHeaders(),
            data: { force: true },
          });
          expect(closed.ok(), await closed.text()).toBe(true);
          // An agent with a session still closing is refused.
          await expect
            .poll(async () => {
              const deleted = await request.delete(`/api/agents/${agent}`, {
                headers: apiHeaders(),
              });
              return deleted.status();
            })
            .toBe(200);
        }
      });

      test('an agent is given its tools by served name, and a turn that calls one with no connection says so', async ({
        page,
        request,
      }) => {
        test.slow();
        const tool = await createTool(request, API_KEY, { code: ECHO });
        const echo = `${tool.name}__echo`;
        await seedCredential(page, API_KEY);
        // A worker may still be binding a tool just listed.
        await expect(async () => {
          await page.goto('/agents?create=true');
          await page
            .getByRole('combobox', { name: 'Add a tool', exact: true })
            .click({ timeout: 5_000 });
          await page
            .getByRole('combobox', { name: 'Search tools', exact: true })
            .fill(echo, { timeout: 5_000 });
          await page.getByRole('option', { name: toolOptionName(echo) }).click({ timeout: 5_000 });
        }).toPass({ timeout: 60_000 });
        await expect(page.getByRole('button', { name: `Remove tool ${echo}` })).toBeVisible();

        const agent = uniq('assistant').replace('_', '-');
        await expect(async () => {
          const created = await request.post('/api/agents', {
            headers: apiHeaders(),
            data: {
              name: agent,
              instructions: 'Answer in one line.',
              kind: 'e2e-fake-kind',
              tools: [echo],
              kind_settings: { input_calls: true },
            },
          });
          expect(created.ok(), await created.text()).toBe(true);
        }).toPass({ timeout: 60_000 });
        const started = await request.post('/api/sessions', {
          headers: apiHeaders(),
          data: { agent },
        });
        expect(started.ok(), await started.text()).toBe(true);
        const { id } = ((await started.json()) as { data: { id: string } }).data;
        opened.push({ id, agent });
        await expect
          .poll(
            async () => {
              const read = await request.get(`/api/sessions/${id}`, { headers: apiHeaders() });
              expect(read.status(), await read.text()).toBe(200);
              return ((await read.json()) as { data: { state: string } }).data.state;
            },
            { timeout: 60_000 },
          )
          .toBe('idle');

        await page.goto(`/sessions?session=${id}`);
        await page
          .getByRole('textbox', { name: 'Message' })
          .fill(JSON.stringify({ tool: echo, arguments: { text: 'one' } }));
        await page.getByRole('button', { name: 'Send', exact: true }).click();
        await expect(
          page.getByText(`you have no connection for ${tool.display_name}: connect it`).first(),
        ).toBeVisible({ timeout: 30_000 });
      });
    },
  );
});
