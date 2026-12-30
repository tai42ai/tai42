/**
 * Custom connectors whose server runs in a sandbox, over the real stack, whose provider starts
 * each one as a process of a session.
 *
 * A program that does not start keeps its maker in the dialog, which says why; mended, it starts
 * while the dialog says so, and the connector's page holds what it was made of: the program, the
 * connectors it is given, where it runs and the key it runs as. A tool whose served name is too
 * long is listed with the reason it is left out. Another person reads the same page as its
 * owner's, a connector lent to the owner under its lender's name and the owner's variables by name
 * alone, and a server started by a command shows its arguments and values.
 */
import { expect, type APIRequestContext, type Locator } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';
import {
  API_KEY,
  apiHeaders,
  awaitMutation,
  card,
  createMemberSession,
  emailOf,
  endThingsOf,
  fact,
  mintKey,
  openConnector,
  openConnectors,
  principalId,
  revokeKey,
  setDeploymentSettings,
  uniq,
} from './helpers';
import { test } from './test';

const declared = needs(
  'kind:connectors',
  'kind:identity',
  'kind:accounts',
  'mutable',
  'setting:fixture-connector',
  'setting:connector-type:e2e-owner-session',
  'setting:sandbox',
);

test.describe('', { tag: declared }, () => {
  /** The type of a server that runs in its owner's session, over connectors and variables. */
  const OWNER_TYPE = 'e2e-owner-session';
  /** The fixture connector a server is given. */
  const WIDGETS = { connector: 'e2e_widgets', service: 'E2E Widgets' };
  const VALUES_LINE = "These values are the maker's and the same for everyone who connects.";

  interface CustomConnector {
    readonly id: string;
    readonly name: string;
    readonly source: { readonly owner_display_name: string };
  }

  /** The connectors a test made, and the keys they run as. */
  const made: string[] = [];
  const minted: string[] = [];
  /** The sessions of the members whose connectors a test's are given. */
  const givers: string[] = [];

  test.beforeEach(async ({ request }) => {
    // The provider runs a server on its host: the image is a name, which it never pulls.
    await setDeploymentSettings(request, {
      CONNECTORS_COMMAND_IMAGE: `registry.e2e.test/command@sha256:${'0'.repeat(64)}`,
    });
  });

  test.afterEach(async ({ request }) => {
    for (const id of made.splice(0)) {
      const deleted = await request.delete(`/api/connectors/${id}`, { headers: apiHeaders() });
      expect(deleted.status(), await deleted.text()).toBe(200);
    }
    for (const key of minted.splice(0)) await revokeKey(request, key);
    for (const key of givers.splice(0)) await endThingsOf(request, key);
    await setDeploymentSettings(request, { CONNECTORS_COMMAND_IMAGE: '' });
  });

  /** The connector an answer of a create holds, deleted after the test. */
  function keep(answer: unknown): CustomConnector {
    const { data } = answer as { data: CustomConnector };
    made.push(data.id);
    return data;
  }

  /** The program the owner's type starts a new connector with. */
  async function exampleProgram(request: APIRequestContext): Promise<string> {
    const listed = await request.get('/api/connectors', { headers: apiHeaders() });
    expect(listed.status(), await listed.text()).toBe(200);
    const { types } = (
      (await listed.json()) as {
        data: {
          types: { id: string; definition: { field: string; example: string | null }[] }[];
        };
      }
    ).data;
    const example = types
      .find(({ id }) => id === OWNER_TYPE)
      ?.definition.find(({ field }) => field === 'source')?.example;
    if (example == null) throw new Error(`the type ${OWNER_TYPE} holds no example program`);
    return example;
  }

  /** Go on from the step the dialog stands on. */
  async function next(dialog: Locator): Promise<void> {
    await dialog.getByRole('button', { name: 'Next', exact: true }).click();
  }

  test('a program is written, refused by its start, mended and made, and its page says what it is', async ({
    page,
    request,
  }) => {
    test.slow();
    const service = uniq('Board');
    const relayKey = uniq('relay-key');
    await mintKey(request, { userId: relayKey, description: 'runs a connector' });
    minted.push(relayKey);
    const dialog = page.getByRole('dialog', { name: 'Add custom connector' });
    const connectors = dialog.getByRole('group', { name: 'Connectors (optional)' });
    /** Open the dialog on the server of the type whose connectors its maker picks. */
    const openServer = async (): Promise<void> => {
      await openConnectors(page, API_KEY);
      await page.getByRole('button', { name: 'Add custom connector' }).click();
      await dialog.getByRole('radio', { name: "E2E server with its owner's connectors" }).click();
      await next(dialog);
    };
    // The stack installs connectors, so a list that holds none is the answer's here.
    const reads = ({ pathname }: URL): boolean => pathname === '/api/connectors';
    await page.route(reads, async (route) => {
      const answer = await route.fetch();
      const { data } = (await answer.json()) as { data: Record<string, unknown> };
      await route.fulfill({ response: answer, json: { data: { ...data, connectors: [] } } });
    });
    await openServer();
    await expect(connectors.getByText('None', { exact: true })).toBeVisible();
    await page.unroute(reads);
    await openServer();

    const program = dialog.getByRole('textbox', { name: 'Program', exact: true });
    await expect(program).toHaveValue(/TOOL = "given"/);
    await expect(dialog).toContainText('An MCP server over stdio, run with python3.');
    await expect(dialog).toContainText('Tab moves on · Ctrl-] indents (Cmd-] on a Mac)');
    const example = await program.inputValue();
    await connectors.getByRole('checkbox', { name: WIDGETS.service, exact: true }).click();
    const picked = connectors.getByTestId(`connector-id-${WIDGETS.connector}`);
    await expect(picked).toContainText(WIDGETS.connector);
    await expect(picked.getByRole('button', { name: 'Copy', exact: true })).toBeVisible();
    const profile = dialog.getByRole('combobox', { name: 'Sandbox profile' });
    await expect(profile).toHaveText('Deployment default');
    await profile.click();
    await page.getByRole('option', { name: /^relay-room — / }).click();
    const runsAs = dialog.getByRole('combobox', { name: 'Runs as' });
    await expect(runsAs).toHaveText('None');
    await expect(dialog).toContainText('The key this connector fires as; one of your keys.');
    await runsAs.click();
    await page.getByRole('option', { name: new RegExp(`^${relayKey} — `) }).click();
    await dialog.getByLabel('Display name', { exact: true }).fill(service);
    await expect(dialog.getByRole('radio', { name: 'No credential' })).toBeChecked();
    const closing = 'raise SystemExit("the board is closed")';
    await program.fill(closing);
    await program.press('Control+]');
    await expect(program).toHaveValue(`    ${closing}`);
    await program.press('Control+[');
    await expect(program).toHaveValue(closing);
    await program.press('Tab');
    await expect(program).not.toBeFocused();
    await expect(program).toHaveValue(closing);
    await next(dialog);

    const create = dialog.getByRole('button', { name: 'Create', exact: true });
    await expect(dialog.getByRole('radio', { name: 'Only me' })).toBeChecked();
    await create.click();
    const refused = dialog.getByRole('alert').filter({ hasText: `${service} did not start:` });
    await expect(refused.locator('code')).toContainText('Connection closed', { timeout: 60_000 });

    // The step before is there to mend it on, with all that was filled.
    await dialog
      .getByRole('navigation', { name: 'Add custom connector steps' })
      .getByRole('button', { name: /^Server/ })
      .click();
    await expect(program).toHaveValue(/the board is closed/);
    // It serves a tool of a name too long beside its own, and starts slowly enough to be seen.
    await program.fill(
      example
        .replace(
          'return {"tools": _TOOLS}',
          'return {"tools": [*_TOOLS, {**_TOOLS[0], "name": "given_" + "x" * 60}]}',
        )
        .replace('if __name__', 'import time\n\ntime.sleep(3)\n\nif __name__'),
    );
    await next(dialog);
    const answered = awaitMutation(
      page,
      (r) => new URL(r.url()).pathname === '/api/connectors' && r.request().method() === 'POST',
    );
    await create.click();
    await expect(
      dialog.getByRole('status').filter({ hasText: `Starting ${service}…` }),
    ).toBeVisible();
    const answer = await answered;
    expect(answer.status(), await answer.text()).toBe(201);
    const connector = keep(await answer.json());
    const owner = connector.source.owner_display_name;
    await expect(dialog).toContainText(`This server runs in ${owner}'s sandbox.`);
    await dialog.getByRole('button', { name: 'Skip for now' }).click();
    await expect(dialog).toBeHidden();

    await openConnector(page, API_KEY, connector.id);
    const about = card(page, 'About');
    await expect(fact(about, 'Type')).toHaveText("E2E server with its owner's connectors");
    await expect(fact(about, 'Name')).toContainText(`Tools are named ${connector.name}__<tool>.`);
    await expect(fact(about, 'Program')).toContainText('time.sleep(3)');
    await expect(fact(about, 'Program').getByRole('button', { name: 'Copy code' })).toBeVisible();
    const given = fact(about, 'Connectors');
    await expect(given).toContainText(`Calls use ${owner}'s own accounts at these.`);
    await expect(given).toContainText(WIDGETS.connector);
    await expect(about).toContainText(VALUES_LINE);
    await expect(about).toContainText("Runs in its owner's sandbox, whoever calls it.");
    await expect(fact(about, 'Credential')).toHaveText('No credential');
    await expect(fact(about, 'Sandbox profile')).toHaveText('relay-room');
    await expect(fact(about, 'Runs as')).toHaveText(relayKey);
    await expect(fact(about, 'Reach')).toHaveText('Only you');
    await expect(fact(about, 'Owner')).toHaveText(owner);

    const tools = card(page, 'Tools').getByRole('listitem');
    const long = `${connector.name}__given_${'x'.repeat(60)}`;
    await expect(tools).toHaveCount(2);
    await expect(
      tools.filter({ hasText: `— skipped: ${long} is longer than 64 characters` }),
    ).toHaveCount(1);
    await expect(
      tools.filter({ has: page.getByText(`${connector.name}__given`, { exact: true }) }),
    ).not.toContainText('skipped');

    await given.getByRole('link', { name: WIDGETS.service, exact: true }).click();
    await expect(
      page.getByRole('heading', { name: WIDGETS.service, exact: true, level: 1 }),
    ).toBeVisible();
  });

  test("another person reads the owner's connectors and variables by name, and where the server runs", async ({
    page,
    request,
  }) => {
    test.slow();
    const service = uniq('Board');
    const member = await createMemberSession(request, 'editor');
    givers.push(member);
    // One of the connectors it is given is the member's, shared with its owner.
    const given = `Alerts ${uniq('board')}`;
    const lent = await request.post('/api/connectors', {
      headers: apiHeaders(member),
      data: {
        name: uniq('alerts'),
        display_name: given,
        type: 'mcp-url',
        definition: { url: 'http://127.0.0.1:9/mcp' },
        credential: { kind: 'none' },
        with: [await principalId(request, API_KEY)],
      },
    });
    expect(lent.status(), await lent.text()).toBe(201);
    const { id: givenId } = ((await lent.json()) as { data: CustomConnector }).data;
    const created = await request.post('/api/connectors', {
      headers: apiHeaders(),
      data: {
        name: uniq('board'),
        display_name: service,
        type: OWNER_TYPE,
        definition: {
          source: await exampleProgram(request),
          connectors: [WIDGETS.connector, givenId],
          variables: ['RELAY_REGION', 'RELAY_TOKEN'],
        },
        credential: { kind: 'none' },
        with: [await principalId(request, member)],
      },
    });
    expect(created.status(), await created.text()).toBe(201);
    const connector = keep(await created.json());
    const owner = connector.source.owner_display_name;

    await openConnector(page, member, connector.id);
    const about = card(page, 'About');
    await expect(fact(about, 'Connectors')).toContainText(
      `Calls use ${owner}'s own accounts at these.`,
    );
    const entries = fact(about, 'Connectors').getByRole('listitem');
    await expect(entries).toHaveText([
      `${WIDGETS.service} ${WIDGETS.connector}`,
      `${given} ${givenId} (${await emailOf(request, member)}'s)`,
    ]);
    // One its owner reaches no more is told by its id alone.
    const unshared = await request.post(`/api/connectors/${givenId}/unshare`, {
      headers: apiHeaders(member),
    });
    expect(unshared.status(), await unshared.text()).toBe(200);
    await page.reload();
    await expect(entries.nth(1)).toHaveText(givenId);
    const variables = fact(about, 'Variables');
    await expect(variables).toContainText(`Calls read these as ${owner}'s values.`);
    await expect(variables.getByRole('listitem')).toHaveText([
      'RELAY_REGION',
      /^RELAY_TOKEN\s*Secret$/,
    ]);
    await expect(fact(about, 'Runs as')).toHaveText('None');
    await expect(fact(about, 'Sandbox profile')).toHaveCount(0);
    await expect(fact(about, 'Owner')).toHaveText(owner);

    await card(page, 'Your connection')
      .getByRole('button', { name: 'Connect', exact: true })
      .click();
    const dialog = page.getByRole('dialog', { name: `Connect ${service}` });
    await expect(dialog).toContainText(
      `${service} takes no credential. Connecting lets your agents use its tools.`,
    );
    await expect(dialog).toContainText(`This server runs in ${owner}'s sandbox.`);
  });

  test('a server started by a command shows its arguments and its values', async ({ page }) => {
    test.slow();
    const service = uniq('Relay');
    await openConnectors(page, API_KEY);
    await page.getByRole('button', { name: 'Add custom connector' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add custom connector' });
    await dialog.getByRole('radio', { name: 'MCP server by command' }).click();
    await next(dialog);
    await dialog.getByLabel('Command', { exact: true }).fill('python3');
    await dialog.getByLabel('Arguments (optional)', { exact: true }).fill('-m\nrelay_server');
    await dialog.getByRole('button', { name: 'Add Environment' }).click();
    await dialog.getByLabel('Environment 1 name', { exact: true }).fill('RELAY_MODE');
    await dialog.getByLabel('Environment 1 value', { exact: true }).fill('quiet');
    await dialog.getByLabel('Display name', { exact: true }).fill(service);
    await dialog.getByRole('radio', { name: 'No credential' }).click();
    await next(dialog);
    const answered = awaitMutation(
      page,
      (r) => new URL(r.url()).pathname === '/api/connectors' && r.request().method() === 'POST',
    );
    await dialog.getByRole('button', { name: 'Create', exact: true }).click();
    const answer = await answered;
    expect(answer.status(), await answer.text()).toBe(201);
    const connector = keep(await answer.json());
    await dialog.getByRole('button', { name: 'Skip for now' }).click();
    await expect(dialog).toBeHidden();

    await openConnector(page, API_KEY, connector.id);
    const about = card(page, 'About');
    await expect(fact(about, 'Command')).toHaveText('python3');
    await expect(fact(about, 'Arguments').getByRole('listitem')).toHaveText(['-m', 'relay_server']);
    await expect(fact(about, 'Environment')).toHaveText('RELAY_MODE: quiet');
    await expect(card(page, 'Tools')).toContainText('No tools listed yet.');
  });
});
