/**
 * The server-rendered callback form page in a real browser: a channel-delivered form
 * question mints a callback ticket, and `GET /api/interactions/callback/{ticket}` serves
 * the schema-rendered page under its own content-security policy. A display block's
 * image must actually LOAD there — the policy is enforced by the browser alone, so only a
 * browser proves a display image is drawn rather than blocked.
 *
 * The web channel is the delivery vehicle (the core renders the same page for every
 * channel that opens it); the ticket is read from the SUT Redis, as the pytest harness
 * reads it, because the admin API never serializes it. The remote https image is served
 * by a Playwright route, so the load needs no network while the page policy still governs
 * whether the browser may issue it. A reacting form's reaction may fill an image slot: its
 * https value is drawn as the slot's picture under the same policy, and a `null` returns the
 * slot to its alt text.
 *
 * The `@docs` test also writes the page's docs screenshot, `form-field-error.png`, into
 * `SHOTS_OUT` (a gitignored local default when unset): the form with a broken email
 * address and the platform's sentence under the field. The timed-range test writes
 * `callback-page-range-times-error.png` there too: the range group with each time under
 * its date and the time sentence in the group's row. The page has no colour theme, so each
 * shot is one image, cropped to what it shows.
 *
 * What the page does between its replies (a late or failed reaction, a second press, a refusal)
 * is driven against a parked reacting form whose reaction replies the test gives itself.
 */
import assert from 'node:assert/strict';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  type APIRequestContext,
  type APIResponse,
  expect,
  type Page,
  test,
} from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { apiHeaders, resolveCallbackTicket, resolveWebVisitorId, uniq } from './helpers';

test.describe('', { tag: needs('kind:channels:web', 'kind:interactions', 'store:redis') }, () => {
  /** Where the page shots land: `SHOTS_OUT` when set, else a gitignored dir beside the tests. */
  const SHOTS_OUT =
    process.env.SHOTS_OUT ?? fileURLToPath(new URL('../docs-shots-output', import.meta.url));

  /** A 1x1 PNG: the bytes the routed remote image answers with. */
  const PNG_1X1 = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC',
    'base64',
  );

  /** The remote https source a display block names; answered by the route below. */
  const DISPLAY_IMAGE_URL = 'https://images.e2e.test/display.png';

  const SCHEMA = {
    type: 'object',
    required: [] as string[],
    properties: { notes: { type: 'string', title: 'Notes' } },
  };

  const PAGES = [
    {
      title: 'Look',
      elements: [
        { kind: 'image', src: DISPLAY_IMAGE_URL, alt: 'A display image' },
        { kind: 'field', name: 'notes' },
      ],
    },
  ];

  /**
   * The zone a date-time question names, which a channel that reads a clock time asks for. It is not the
   * browser's, so an answer with the browser's offset shows that the page wrote it.
   */
  const ASKED_TIME_ZONE = 'America/New_York';

  /** A parked form ask on the callback page: its ticket and the blocked `run-tool` call. */
  interface CallbackForm {
    ticket: string;
    answered: Promise<APIResponse>;
  }

  /** Register a fresh browser visitor on the web chat page and return its channel recipient. */
  async function registerWebVisitor(page: Page, prefix: string): Promise<string> {
    const identity = uniq(prefix).replace(/_/g, '-');
    await page.goto(`/api/channels/web/chat/${identity}`);
    const visitorId = await resolveWebVisitorId(page, identity);
    return `${identity}:${visitorId}`;
  }

  /**
   * Park a blocking web-channel form ask at a freshly registered browser visitor and open its
   * callback page: the chat page registers the visitor, the ask fires WITHOUT being awaited
   * (it parks until the page submits), and the page is loaded from the ticket minted for it.
   */
  async function openCallbackForm(
    page: Page,
    request: APIRequestContext,
    prefix: string,
    ask: Record<string, unknown>,
  ): Promise<CallbackForm> {
    const question = uniq(`${prefix}_q`);
    const recipient = await registerWebVisitor(page, prefix);

    const answered = request.post('/api/run-tool', {
      headers: apiHeaders(),
      timeout: 90_000,
      data: {
        tool_name: 'ask',
        arguments: {
          question,
          channel: 'web',
          recipient,
          answer_format: 'form',
          timeout: 120,
          ...ask,
        },
      },
    });

    // The pending interaction's id, then the callback ticket minted for it.
    let interactionId = '';
    await expect
      .poll(
        async () => {
          const listRes = await request.get('/api/interactions', { headers: apiHeaders() });
          expect(listRes.status(), await listRes.text()).toBe(200);
          const items = (
            (await listRes.json()) as {
              data: { items: { interaction_id: string; question: string }[] };
            }
          ).data.items;
          interactionId = items.find((item) => item.question === question)?.interaction_id ?? '';
          return interactionId;
        },
        { timeout: 15_000, message: `pending interaction for ${question} never appeared` },
      )
      .not.toBe('');
    const ticket = await resolveCallbackTicket(interactionId);
    return { ticket, answered };
  }

  /** Navigate to the callback page of `ticket`, asserting it is served. */
  async function gotoCallbackPage(page: Page, ticket: string): Promise<void> {
    const res = await page.goto(`/api/interactions/callback/${ticket}`);
    expect(res?.status()).toBe(200);
  }

  /** The resolved ask's result, asserting the blocked `run-tool` call returned it. */
  async function askResult(answered: Promise<APIResponse>): Promise<unknown> {
    const askRes = await answered;
    expect(askRes.status(), await askRes.text()).toBe(200);
    return ((await askRes.json()) as { data: unknown }).data;
  }

  test('the callback form page draws a display-block image from a remote https source', async ({
    page,
    request,
  }) => {
    const notes = uniq('notes');
    const { ticket, answered } = await openCallbackForm(page, request, 'formpage', {
      schema: SCHEMA,
      pages: PAGES,
    });

    await page.route(DISPLAY_IMAGE_URL, (route) =>
      route.fulfill({ status: 200, contentType: 'image/png', body: PNG_1X1 }),
    );
    await gotoCallbackPage(page, ticket);

    // The display image LOADED: a blocked or failed image settles with naturalWidth 0.
    const image = page.locator('img[alt="A display image"]');
    await expect(image).toHaveAttribute('src', DISPLAY_IMAGE_URL);
    await expect
      .poll(() => image.evaluate((el: HTMLImageElement) => (el.complete ? el.naturalWidth : -1)), {
        timeout: 10_000,
      })
      .toBeGreaterThan(0);

    // The page still answers: submitting resolves the parked ask with the entered value.
    await page.locator('[data-field="notes"]').fill(notes);
    await page.getByRole('button', { name: 'Submit' }).click();
    expect(await askResult(answered)).toEqual({
      kind: 'result',
      result: { answer: { notes }, reply_to: null, params: null },
    });
  });

  test.describe('in a browser of another time zone', () => {
    test.use({ timezoneId: 'Asia/Jerusalem' });

    test("the callback form page reads from the right and answers with the browser's offset", async ({
      page,
      request,
    }) => {
      const { ticket, answered } = await openCallbackForm(page, request, 'formzone', {
        time_zone: ASKED_TIME_ZONE,
        schema: {
          type: 'object',
          required: ['agree'],
          properties: {
            at: { type: 'string', format: 'date-time', title: 'מועד' },
            agree: { type: 'boolean', control: 'radio', title: 'להתחיל מיד' },
          },
        },
        pages: [
          { title: 'מועד', elements: [{ kind: 'field', name: 'at' }], button_label: 'הבא' },
          { title: 'אישור', elements: [{ kind: 'field', name: 'agree' }], button_label: 'שליחה' },
        ],
        wording: {
          form: {
            step_progress: 'שלב {step} מתוך {steps}',
            fields: { agree: { true_label: 'כן', false_label: 'לא' } },
          },
          answer_page: { submitted: { heading: 'תודה', text: 'התשובה נשלחה.' } },
        },
      });
      await gotoCallbackPage(page, ticket);
      const readsFromTheRight = async (...drawn: string[]) => {
        for (const selector of drawn) {
          const direction = await page
            .locator(selector)
            .evaluate((node) => getComputedStyle(node).direction);
          expect(direction, selector).toBe('rtl');
        }
      };

      await readsFromTheRight('[data-step-progress]', '[data-field-row="at"]', '.nav');
      const at = page.locator('[data-field="at"]');
      await at.focus();
      // A day typed without its hour is an unfinished value, which the browser keeps to itself.
      await at.pressSequentially('07012026');
      await page.getByRole('button', { name: 'הבא' }).click();
      await expect(page.locator('[data-field-row="at"]')).toContainText('Enter a date and a time');
      await at.fill('2026-07-01T09:30');
      await page.getByRole('button', { name: 'הבא' }).click();
      await readsFromTheRight('[data-field-row="agree"]', '.nav');
      await page.getByLabel('כן').check();
      await page
        .locator('body')
        .screenshot({ path: join(SHOTS_OUT, 'callback-page-right-to-left.png') });
      await page.getByRole('button', { name: 'שליחה' }).click();
      expect(await askResult(answered)).toEqual({
        kind: 'result',
        result: {
          answer: { at: '2026-07-01T09:30:00+03:00', agree: true },
          reply_to: null,
          params: null,
        },
      });
      await expect(page.getByRole('heading', { name: 'תודה' })).toBeVisible();
      await readsFromTheRight('h1', 'body > p');
    });
  });

  /** Two fields with a body text placed between them on one page. */
  const BETWEEN_SCHEMA = {
    type: 'object',
    required: [] as string[],
    properties: {
      first: { type: 'string', title: 'First' },
      second: { type: 'string', title: 'Second' },
    },
  };
  const BETWEEN_PAGES = [
    {
      title: 'Order',
      elements: [
        { kind: 'field', name: 'first' },
        { kind: 'body', text: 'Between the fields' },
        { kind: 'field', name: 'second' },
      ],
    },
  ];

  test('the callback form page draws a display element between the two fields it sits between', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formbetween', {
      schema: BETWEEN_SCHEMA,
      pages: BETWEEN_PAGES,
    });
    await gotoCallbackPage(page, ticket);

    // In document order: the first field's row, then the body text, then the second field's row.
    await expect(page.getByText('Between the fields')).toBeVisible();
    const drawn = await page
      .locator('[data-field-row], .display-body')
      .evaluateAll((nodes) =>
        nodes.map((node) => node.getAttribute('data-field-row') ?? node.textContent),
      );
    expect(drawn).toEqual(['first', 'Between the fields', 'second']);

    await page.locator('[data-field="first"]').fill('one');
    await page.locator('[data-field="second"]').fill('two');
    await page.getByRole('button', { name: 'Submit' }).click();
    expect(await askResult(answered)).toEqual({
      kind: 'result',
      result: { answer: { first: 'one', second: 'two' }, reply_to: null, params: null },
    });
  });

  /** The https source the `e2e_form_image_reaction` handler fills the `chart` image slot with. */
  const SLOT_IMAGE_URL = 'https://images.e2e.test/slot.png';

  /** A reacting form whose `picture` pick fills (`show`) or clears (`clear`) two slots. */
  const SLOTTED_SCHEMA = {
    type: 'object',
    required: [] as string[],
    properties: { picture: { type: 'string', enum: ['show', 'clear'], title: 'Picture' } },
  };

  const SLOTTED_PAGES = [
    {
      title: 'Look',
      elements: [
        { kind: 'image', slot: 'chart', alt: 'Chart' },
        { kind: 'body', slot: 'total', text: 'pending' },
        { kind: 'field', name: 'picture' },
      ],
    },
  ];

  // Parking a form with a picture slot takes a probe tool; that extra need rides a nested group
  // so the tests around it keep their lighter declaration.
  test.describe('with a reacting picture slot', { tag: needs('probe-tools') }, () => {
    test("the callback form page draws a reaction's picture in an image slot and clears it on null", async ({
      page,
      request,
    }) => {
      const recipient = await registerWebVisitor(page, 'formslot');
      const parked = await request.post('/api/run-tool', {
        headers: apiHeaders(),
        timeout: 30_000,
        data: {
          tool_name: 'e2e_reacting_form_ask',
          arguments: {
            question: uniq('formslot_q'),
            channel: 'web',
            recipient,
            schema: SLOTTED_SCHEMA,
            pages: SLOTTED_PAGES,
            reactions: { field_changed: ['picture'] },
            reaction_tool: 'e2e_form_image_reaction',
            expiry_seconds: 120,
          },
        },
      });
      expect(parked.status(), await parked.text()).toBe(200);
      const { interaction_id: interactionId } = (
        (await parked.json()) as { data: { result: { interaction_id: string } } }
      ).data.result;
      const ticket = await resolveCallbackTicket(interactionId);

      await page.route(SLOT_IMAGE_URL, (route) =>
        route.fulfill({ status: 200, contentType: 'image/png', body: PNG_1X1 }),
      );
      await gotoCallbackPage(page, ticket);

      // Before any reaction the source-less image slot shows its alt text.
      const chart = page.locator('[data-slot="chart"]');
      const total = page.locator('[data-slot="total"]');
      await expect(chart).toHaveText('Chart');
      await expect(page.locator('img[data-slot="chart"]')).toHaveCount(0);

      // The reaction's value becomes the slot's picture, and the picture LOADED.
      await page.locator('input[data-field="picture"][value="show"]').check();
      const image = page.locator('img[data-slot="chart"]');
      await expect(image).toHaveAttribute('src', SLOT_IMAGE_URL);
      await expect(image).toHaveAttribute('alt', 'Chart');
      await expect
        .poll(
          () => image.evaluate((el: HTMLImageElement) => (el.complete ? el.naturalWidth : -1)),
          {
            timeout: 10_000,
          },
        )
        .toBeGreaterThan(0);
      await expect(total).toHaveText('shown');

      // A null leaves both slots unfilled: the image slot shows its alt text, the text slot its own text.
      await page.locator('input[data-field="picture"][value="clear"]').check();
      await expect(page.locator('img[data-slot="chart"]')).toHaveCount(0);
      await expect(chart).toHaveText('Chart');
      await expect(total).toHaveText('pending');

      // The page still answers: submitting closes the parked form.
      await page.getByRole('button', { name: 'Submit' }).click();
      await expect(page.getByText('Your response has been submitted.')).toBeVisible();
    });
  });

  /** A form whose fields carry the shapes the page catches itself, and one only the door refuses. */
  const SHAPED_SCHEMA = {
    type: 'object',
    required: ['email'] as string[],
    properties: {
      email: { type: 'string', format: 'email', title: 'Email address' },
      code: { type: 'string', pattern: '^[0-9]{4}$', title: 'Code' },
      even: { type: 'integer', multipleOf: 2, title: 'Even' },
    },
  };

  test('the callback form page stops a broken shape under its field and pins the door refusal', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formshape', {
      schema: SHAPED_SCHEMA,
      wording: { form: { fields: { email: { invalid: 'Enter your full address' } } } },
    });
    await gotoCallbackPage(page, ticket);

    const row = (name: string) => page.locator(`[data-field-row="${name}"]`);
    const answers: number[] = [];
    page.on('request', (req) => {
      if (req.method() === 'POST' && req.url().includes(`/api/interactions/callback/${ticket}`)) {
        answers.push(1);
      }
    });
    const submit = page.getByRole('button', { name: 'Submit' });

    // "dhdhdh" is no address: the page keeps it, shows the caller's sentence under the field and
    // sends nothing.
    await page.locator('[data-field="email"]').fill('dhdhdh');
    await submit.click();
    await expect(row('email').locator('.field-error')).toHaveText('Enter your full address');
    // An address with no dotted domain passes the browser's own check but not the platform's shape.
    await page.locator('[data-field="email"]').fill('alice@example');
    await submit.click();
    await expect(row('email').locator('.field-error')).toHaveText('Enter your full address');

    // A pattern mismatch shows the platform's sentence under its own field.
    await page.locator('[data-field="email"]').fill('alice@example.org');
    await page.locator('[data-field="code"]').fill('12a4');
    await submit.click();
    await expect(row('code').locator('.field-error')).toHaveText(
      'This value is not in the expected form',
    );
    await expect(row('email').locator('.field-error')).toHaveCount(0);
    expect(answers).toEqual([]);

    // A shape only the door checks (multipleOf) leaves the page; the door's refusal is pinned under
    // the field it names, and the ask stays answerable.
    await page.locator('[data-field="code"]').fill('1234');
    await page.locator('[data-field="even"]').fill('3');
    await submit.click();
    await expect(row('even').locator('.field-error')).toHaveText('Not an accepted value');
    expect(answers).toEqual([1]);

    // A clean answer resolves the parked ask.
    await page.locator('[data-field="even"]').fill('4');
    await submit.click();
    expect(await askResult(answered)).toEqual({
      kind: 'result',
      result: {
        answer: { email: 'alice@example.org', code: '1234', even: 4 },
        reply_to: null,
        params: null,
      },
    });
  });

  /** Two steps: a required label first, then a free note. */
  const REQUIRED_STEP_SCHEMA = {
    type: 'object',
    required: ['label'] as string[],
    properties: {
      label: { type: 'string', title: 'Label' },
      note: { type: 'string', title: 'Note' },
    },
  };
  const REQUIRED_STEP_PAGES = [
    { title: 'Label', elements: [{ kind: 'field', name: 'label' }] },
    { title: 'Note', elements: [{ kind: 'field', name: 'note' }] },
  ];

  for (const own of [true, false]) {
    test(`the callback form page holds a step on an empty required field ${
      own ? "with the caller's sentence pinned under it" : "with the browser's own check"
    }`, async ({ page, request }) => {
      const { ticket, answered } = await openCallbackForm(
        page,
        request,
        own ? 'formreqown' : 'formreq',
        {
          schema: REQUIRED_STEP_SCHEMA,
          pages: REQUIRED_STEP_PAGES,
          ...(own
            ? { wording: { form: { fields: { label: { required: 'Write a label first' } } } } }
            : {}),
        },
      );
      await gotoCallbackPage(page, ticket);

      const labelStep = page.locator('section.step[data-page-title="Label"]');
      const noteStep = page.locator('section.step[data-page-title="Note"]');
      const labelError = page.locator('[data-field-row="label"] .field-error');
      await page.getByRole('button', { name: 'Next' }).click();

      // The empty required label holds the step either way.
      await expect(labelStep).toBeVisible();
      await expect(noteStep).toBeHidden();
      if (own) {
        await expect(labelError).toHaveText('Write a label first');
      } else {
        // No caller sentence: the browser's own required check holds the step and nothing is pinned.
        await expect(labelError).toHaveCount(0);
        expect(
          await page
            .locator('[data-field="label"]')
            .evaluate((el) => (el as HTMLInputElement).validity.valueMissing),
        ).toBe(true);
      }

      await page.locator('[data-field="label"]').fill('Alpha');
      await page.getByRole('button', { name: 'Next' }).click();
      await expect(noteStep).toBeVisible();
      await page.getByRole('button', { name: 'Submit' }).click();
      expect(await askResult(answered)).toEqual({
        kind: 'result',
        result: { answer: { label: 'Alpha' }, reply_to: null, params: null },
      });
    });
  }

  /** The docs shot's form: one required email address, no caller wording. */
  const EMAIL_SCHEMA = {
    type: 'object',
    required: ['email'] as string[],
    properties: { email: { type: 'string', format: 'email', title: 'Email address' } },
  };

  test('the callback form page shows the platform sentence under a broken email address @docs', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formdocs', {
      schema: EMAIL_SCHEMA,
    });
    await gotoCallbackPage(page, ticket);

    // "alice@" has no domain: the page keeps the answer and shows the platform's own sentence
    // under the field, since the ask sets no wording of its own.
    const form = page.locator('#askform');
    await page.locator('[data-field="email"]').fill('alice@');
    await page.getByRole('button', { name: 'Submit' }).click();
    await expect(page.locator('[data-field-row="email"] .field-error')).toHaveText(
      'Enter a valid email address',
    );
    mkdirSync(SHOTS_OUT, { recursive: true });
    await form.screenshot({ path: join(SHOTS_OUT, 'form-field-error.png') });

    // A full address resolves the parked ask.
    await page.locator('[data-field="email"]').fill('alice@example.org');
    await page.getByRole('button', { name: 'Submit' }).click();
    expect(await askResult(answered)).toEqual({
      kind: 'result',
      result: { answer: { email: 'alice@example.org' }, reply_to: null, params: null },
    });
  });

  // Addresses the platform takes and the browser's own email check refuses.
  for (const address of ['josé@example.com', '用户@example.com', 'alice@my_host.example.com']) {
    test(`the callback form page sends the address ${address}`, async ({ page, request }) => {
      const { ticket, answered } = await openCallbackForm(page, request, 'formaddress', {
        schema: EMAIL_SCHEMA,
      });
      await gotoCallbackPage(page, ticket);
      await page.locator('[data-field="email"]').fill(address);
      await page.getByRole('button', { name: 'Submit' }).click();
      expect(await askResult(answered)).toEqual({
        kind: 'result',
        result: { answer: { email: address }, reply_to: null, params: null },
      });
    });
  }

  /** A range whose two `date` ends each have a `timeOf` time, the times declared after both dates. */
  const TIMED_RANGE_SCHEMA = {
    type: 'object',
    required: ['start', 'end'] as string[],
    properties: {
      start: { type: 'string', format: 'date', title: 'From' },
      end: { type: 'string', format: 'date', title: 'To', rangeStart: 'start' },
      start_time: { type: 'string', format: 'time', title: 'From time', timeOf: 'start' },
      end_time: { type: 'string', format: 'time', title: 'To time', timeOf: 'end' },
    },
  };

  /** Record every answer the page posts for `ticket`, so a test can tell the page kept one back. */
  function countAnswers(page: Page, ticket: string): number[] {
    const answers: number[] = [];
    page.on('request', (req) => {
      if (req.method() === 'POST' && req.url().includes(`/api/interactions/callback/${ticket}`)) {
        answers.push(1);
      }
    });
    return answers;
  }

  test('the callback form page draws each time under its date and stops an earlier end time', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formtimed', {
      schema: TIMED_RANGE_SCHEMA,
    });
    await gotoCallbackPage(page, ticket);
    const answers = countAnswers(page, ticket);

    // One range group; each end's time sits under its own date, whatever order the schema declares.
    const group = page.locator('fieldset.daterange');
    await expect(group).toHaveCount(1);
    const drawn = await group
      .locator('[data-field]')
      .evaluateAll((els) => els.map((el) => el.getAttribute('data-field')));
    expect(drawn).toEqual(['start', 'start_time', 'end', 'end_time']);
    await expect(group.locator('.range-end').nth(1).locator('[data-field]')).toHaveCount(2);

    // The same date with an earlier end time: the page keeps the answer, shows the time sentence in
    // the group's row and sends nothing.
    await page.locator('[data-field="start"]').fill('2026-05-01');
    await page.locator('[data-field="end"]').fill('2026-05-01');
    await page.locator('[data-field="start_time"]').fill('10:00');
    await page.locator('[data-field="end_time"]').fill('09:00');
    const submit = page.getByRole('button', { name: 'Submit' });
    await submit.click();
    const rangeRow = page.locator('[data-field-row="start"]');
    await expect(rangeRow.locator('.field-error')).toHaveText(
      'The end time must be on or after the start time',
    );
    expect(answers).toEqual([]);
    mkdirSync(SHOTS_OUT, { recursive: true });
    await rangeRow.screenshot({ path: join(SHOTS_OUT, 'callback-page-range-times-error.png') });

    // A later end time resolves the parked ask with the four strings as entered.
    await page.locator('[data-field="end_time"]').fill('11:30');
    await submit.click();
    expect(await askResult(answered)).toEqual({
      kind: 'result',
      result: {
        answer: { start: '2026-05-01', end: '2026-05-01', start_time: '10:00', end_time: '11:30' },
        reply_to: null,
        params: null,
      },
    });
  });

  test.describe('a range with a date and a time, in a browser of another time zone', () => {
    test.use({ timezoneId: 'Asia/Jerusalem' });

    test('the callback form page orders a date start against a date-time end by written date', async ({
      page,
      request,
    }) => {
      const { ticket, answered } = await openCallbackForm(page, request, 'formmixed', {
        time_zone: ASKED_TIME_ZONE,
        schema: {
          type: 'object',
          required: ['start', 'end'] as string[],
          properties: {
            start: { type: 'string', format: 'date', title: 'From' },
            end: { type: 'string', format: 'date-time', title: 'To', rangeStart: 'start' },
          },
        },
      });
      await gotoCallbackPage(page, ticket);
      const answers = countAnswers(page, ticket);
      const submit = page.getByRole('button', { name: 'Submit' });

      // An end written on an earlier date is out of order on the page itself.
      await page.locator('[data-field="start"]').fill('2026-05-03');
      await page.locator('[data-field="end"]').fill('2026-05-02T23:00');
      await submit.click();
      await expect(page.locator('[data-field-row="end"] .field-error')).toHaveText(
        'The end date must be on or after the start date',
      );
      expect(answers).toEqual([]);

      // The same written date is in order, whatever the time of day.
      await page.locator('[data-field="end"]').fill('2026-05-03T00:30');
      await submit.click();
      expect(await askResult(answered)).toEqual({
        kind: 'result',
        result: {
          answer: { start: '2026-05-03', end: '2026-05-03T00:30:00+03:00' },
          reply_to: null,
          params: null,
        },
      });
    });

    test('the callback form page sends a date-time start with a date end on the same written date', async ({
      page,
      request,
    }) => {
      const { ticket, answered } = await openCallbackForm(page, request, 'formmixedrev', {
        time_zone: ASKED_TIME_ZONE,
        schema: {
          type: 'object',
          required: ['start', 'end'] as string[],
          properties: {
            start: { type: 'string', format: 'date-time', title: 'From' },
            end: { type: 'string', format: 'date', title: 'To', rangeStart: 'start' },
          },
        },
      });
      await gotoCallbackPage(page, ticket);

      await page.locator('[data-field="start"]').fill('2026-05-03T18:00');
      await page.locator('[data-field="end"]').fill('2026-05-03');
      await page.getByRole('button', { name: 'Submit' }).click();
      expect(await askResult(answered)).toEqual({
        kind: 'result',
        result: {
          answer: { start: '2026-05-03T18:00:00+03:00', end: '2026-05-03' },
          reply_to: null,
          params: null,
        },
      });
    });

    test('the callback form page leaves two date-time ends to the door and pins its time refusal', async ({
      page,
      request,
    }) => {
      const { ticket, answered } = await openCallbackForm(page, request, 'forminstant', {
        time_zone: ASKED_TIME_ZONE,
        schema: {
          type: 'object',
          required: ['start', 'end'] as string[],
          properties: {
            start: { type: 'string', format: 'date-time', title: 'From' },
            end: { type: 'string', format: 'date-time', title: 'To', rangeStart: 'start' },
          },
        },
      });
      await gotoCallbackPage(page, ticket);
      const answers = countAnswers(page, ticket);
      const submit = page.getByRole('button', { name: 'Submit' });

      // An end an hour before the start on the same day: the page sends it, and the door's refusal is
      // pinned under the end with the time sentence; the ask stays answerable.
      await page.locator('[data-field="start"]').fill('2026-05-03T10:00');
      await page.locator('[data-field="end"]').fill('2026-05-03T09:00');
      await submit.click();
      await expect(page.locator('[data-field-row="end"] .field-error')).toHaveText(
        'The end time must be on or after the start time',
      );
      expect(answers).toEqual([1]);

      await page.locator('[data-field="end"]').fill('2026-05-03T11:00');
      await submit.click();
      expect(await askResult(answered)).toEqual({
        kind: 'result',
        result: {
          answer: { start: '2026-05-03T10:00:00+03:00', end: '2026-05-03T11:00:00+03:00' },
          reply_to: null,
          params: null,
        },
      });
    });
  });

  test('the callback form page sends an end whose start was filled and then hidden', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formhiddenstart', {
      schema: {
        type: 'object',
        properties: {
          kind: { type: 'string', enum: ['one', 'two'], title: 'Kind' },
          start: {
            type: 'string',
            format: 'date',
            title: 'From',
            visibleWhen: { field: 'kind', equals: 'one' },
          },
          end: { type: 'string', format: 'date', title: 'To', rangeStart: 'start' },
        },
      },
    });
    await gotoCallbackPage(page, ticket);

    // A start typed while shown, then hidden, is no longer half of the range: an end before it goes.
    await page.locator('input[data-field="kind"][value="one"]').check();
    await page.locator('[data-field="start"]').fill('2026-12-12');
    await page.locator('input[data-field="kind"][value="two"]').check();
    await page.locator('[data-field="end"]').fill('2026-12-10');
    await page.getByRole('button', { name: 'Submit' }).click();
    expect(await askResult(answered)).toEqual({
      kind: 'result',
      result: { answer: { kind: 'two', end: '2026-12-10' }, reply_to: null, params: null },
    });
  });

  test('the callback form page bounds the end picker by the shown start date', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formendbound', {
      schema: {
        type: 'object',
        required: ['start', 'end'] as string[],
        properties: {
          start: { type: 'string', format: 'date', title: 'From' },
          end: {
            type: 'string',
            format: 'date',
            title: 'To',
            rangeStart: 'start',
            minDate: '2026-12-01',
          },
        },
      },
      pages: [
        { title: 'First', elements: [{ kind: 'field', name: 'start' }] },
        { title: 'Second', elements: [{ kind: 'field', name: 'end' }] },
      ],
    });
    await gotoCallbackPage(page, ticket);
    const answers = countAnswers(page, ticket);
    const end = page.locator('[data-field="end"]');

    // The end's own minDate holds until a later start raises it; an earlier start leaves it.
    await expect(end).toHaveAttribute('min', '2026-12-01');
    await page.locator('[data-field="start"]').fill('2026-11-20');
    await expect(end).toHaveAttribute('min', '2026-12-01');
    await page.locator('[data-field="start"]').fill('2026-12-12');
    await page.getByRole('button', { name: 'Next' }).click();
    await expect(end).toHaveAttribute('min', '2026-12-12');

    // Under the start but not under its own minDate, the end reads the order sentence.
    await end.fill('2026-12-05');
    await page.getByRole('button', { name: 'Submit' }).click();
    await expect(page.locator('[data-field-row="end"] .field-error')).toHaveText(
      'The end date must be on or after the start date',
    );
    expect(answers).toEqual([]);

    await end.fill('2026-12-12');
    await page.getByRole('button', { name: 'Submit' }).click();
    expect(await askResult(answered)).toEqual({
      kind: 'result',
      result: { answer: { start: '2026-12-12', end: '2026-12-12' }, reply_to: null, params: null },
    });
  });

  /** A page of input fields. */
  const fieldsPage = (title: string, ...names: string[]) => ({
    title,
    elements: names.map((name) => ({ kind: 'field', name })),
  });
  const REVIEW_PAGE = { title: 'Review', kind: 'review', elements: [] as unknown[] };
  const field = (page: Page, name: string) => page.locator(`[data-field="${name}"]`);
  /** Fill a text field and leave it, which is when the page takes it as changed. */
  const change = async (page: Page, name: string, value: string): Promise<void> => {
    await field(page, name).fill(value);
    await field(page, name).blur();
  };
  const choice = (page: Page, name: string, value: string) =>
    page.locator(`input[data-field="${name}"][value="${value}"]`);
  const fieldError = (page: Page, name: string) =>
    page.locator(`[data-field-row="${name}"] .field-error`);
  const shownStep = (page: Page) => page.locator('section.step:visible h2');
  const press = (page: Page, name: 'Back' | 'Next' | 'Submit') =>
    page.getByRole('button', { name }).click();
  const answered200 = (answer: unknown) => ({
    kind: 'result',
    result: { answer, reply_to: null, params: null },
  });

  test('the callback form page reviews the labels of the chosen options', async ({
    page,
    request,
  }) => {
    const sizes = ['s', 'm', 'l', 'xl', 'xxl', 'other'];
    const { ticket, answered } = await openCallbackForm(page, request, 'formlabels', {
      schema: {
        type: 'object',
        properties: {
          slot: { type: 'string', enum: ['slot_1'], title: 'Slot' },
          size: { type: 'string', enum: sizes, title: 'Size' },
          extras: { type: 'array', items: { type: 'string', enum: ['x1', 'x2'] }, title: 'Extras' },
        },
      },
      pages: [fieldsPage('Pick', 'slot', 'size', 'extras'), REVIEW_PAGE],
      data: {
        options: {
          slot: [
            { value: 'slot_1', label: 'Morning', description: 'before noon' },
            { value: 'slot_2', label: 'Evening' },
          ],
          size: sizes.map((value) => ({ value, label: `Size ${value}`, description: 'in stock' })),
          extras: [
            { value: 'x1', label: 'First extra' },
            { value: 'x2', label: 'Second extra' },
          ],
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await choice(page, 'slot', 'slot_1').check();
    await field(page, 'size').selectOption('m');
    await choice(page, 'extras', 'x1').check();
    await choice(page, 'extras', 'x2').check();
    await press(page, 'Next');
    await expect(page.locator('[data-readback] dd')).toHaveText([
      'Morning',
      'Size m',
      'First extra, Second extra',
    ]);
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(
      answered200({ slot: 'slot_1', size: 'm', extras: ['x1', 'x2'] }),
    );
  });

  test('the callback form page sends a form whose required multiple choice is hidden', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formhiddengroup', {
      schema: {
        type: 'object',
        required: ['more', 'which'],
        properties: {
          more: { type: 'string', enum: ['yes', 'no'] },
          which: {
            type: 'array',
            items: { type: 'string', enum: ['a', 'b'] },
            visibleWhen: { field: 'more', equals: 'yes' },
          },
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await choice(page, 'more', 'no').check();
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ more: 'no' }));
  });

  test('the callback form page takes Enter on an earlier page as Next', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formenter', {
      schema: BETWEEN_SCHEMA,
      pages: [fieldsPage('One', 'first'), fieldsPage('Two', 'second')],
    });
    await gotoCallbackPage(page, ticket);
    const answers = countAnswers(page, ticket);
    await field(page, 'first').fill('one');
    await field(page, 'first').press('Enter');
    await expect(shownStep(page)).toHaveText('Two');
    expect(answers).toEqual([]);
    await field(page, 'second').fill('two');
    await field(page, 'second').press('Enter');
    expect(await askResult(answered)).toEqual(answered200({ first: 'one', second: 'two' }));
  });

  test('the callback form page refuses no value for a keyboard hint', async ({ page, request }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formhint', {
      schema: {
        type: 'object',
        properties: {
          link: { type: 'string', inputMode: 'url' },
          contact: { type: 'string', inputMode: 'email' },
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await field(page, 'link').fill('www.example.com');
    await field(page, 'contact').fill('alice');
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(
      answered200({ link: 'www.example.com', contact: 'alice' }),
    );
  });

  test("the callback form page draws the sender's progress and empty-review lines", async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formlines', {
      schema: BETWEEN_SCHEMA,
      pages: [fieldsPage('One', 'first', 'second'), REVIEW_PAGE],
      wording: {
        form: { step_progress: 'Part {step} of {steps}', review_empty: 'Nothing filled yet' },
      },
    });
    await gotoCallbackPage(page, ticket);
    await expect(page.getByText('Part 1 of 2')).toBeVisible();
    await press(page, 'Next');
    await expect(page.getByText('Part 2 of 2')).toBeVisible();
    await expect(page.getByText('Nothing filled yet')).toBeVisible();
    await press(page, 'Back');
    await field(page, 'first').fill('one');
    await press(page, 'Next');
    await expect(page.locator('[data-readback] dd')).toHaveText(['one']);
    await expect(page.getByText('Nothing filled yet')).toHaveCount(0);
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ first: 'one' }));
  });

  test("the callback form page shows the sender's sentence for a field the server refuses", async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formownwords', {
      schema: {
        type: 'object',
        required: ['label'],
        properties: {
          label: { type: 'string', visibleWhen: { field: 'picks', notEmpty: true } },
          picks: { type: 'array', items: { type: 'string', enum: ['a', 'b', 'c'] }, maxItems: 1 },
        },
      },
      pages: [fieldsPage('One', 'label'), fieldsPage('Two', 'picks')],
      wording: {
        form: {
          fields: { label: { required: 'Write a label' }, picks: { invalid: 'Only one, please' } },
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await press(page, 'Next');

    // Page 1's field is asked for only by the pick on page 2, so its absence is the server's to see.
    await choice(page, 'picks', 'a').check();
    await press(page, 'Submit');
    await expect(shownStep(page)).toHaveText('One');
    await expect(fieldError(page, 'label')).toHaveText('Write a label');
    await field(page, 'label').fill('Alpha');
    await press(page, 'Next');
    await choice(page, 'picks', 'b').check();
    await press(page, 'Submit');
    await expect(fieldError(page, 'picks')).toHaveText('Only one, please');
    await choice(page, 'picks', 'b').uncheck();
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ label: 'Alpha', picks: ['a'] }));
  });

  for (const own of [true, false]) {
    test(`the callback form page tells the second of two open pages that the question was already answered${
      own ? " in the sender's words" : ''
    }`, async ({ page, request }) => {
      const { ticket, answered } = await openCallbackForm(
        page,
        request,
        own ? 'formsecondown' : 'formsecond',
        {
          schema: SCHEMA,
          ...(own
            ? {
                wording: {
                  answer_page: { done: { heading: 'Closed', text: 'Somebody answered first' } },
                },
              }
            : {}),
        },
      );
      await gotoCallbackPage(page, ticket);
      const second = await page.context().newPage();
      await gotoCallbackPage(second, ticket);
      await press(page, 'Submit');
      await expect(page.getByText('Your response has been submitted.')).toBeVisible();
      expect(await askResult(answered)).toEqual(answered200({}));
      await press(second, 'Submit');
      await expect(second.getByRole('heading')).toHaveText(own ? 'Closed' : 'Done');
      await expect(
        second.getByText(
          own ? 'Somebody answered first' : 'This interaction has already been answered.',
        ),
      ).toBeVisible();
    });
  }

  test('the callback form page shows a field asked for by one multiple-choice answer', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formbyvalue', {
      schema: {
        type: 'object',
        required: ['why'],
        properties: {
          picks: { type: 'array', items: { type: 'string', enum: ['a', 'b'] } },
          why: { type: 'string', visibleWhen: { field: 'picks', equals: ['a'] } },
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await expect(field(page, 'why')).toBeHidden();
    await choice(page, 'picks', 'a').check();
    await field(page, 'why').fill('because');
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ picks: ['a'], why: 'because' }));
  });

  test('the callback form page hides a chain of dependent fields together', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formchain', {
      schema: {
        type: 'object',
        properties: {
          first: { type: 'string', enum: ['yes', 'no'] },
          second: { type: 'string', visibleWhen: { field: 'first', equals: 'yes' } },
          third: { type: 'string', visibleWhen: { field: 'second', notEmpty: true } },
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await choice(page, 'first', 'yes').check();
    await field(page, 'second').fill('x');
    await field(page, 'third').fill('y');
    await choice(page, 'first', 'no').check();
    await expect(field(page, 'second')).toBeHidden();
    await expect(field(page, 'third')).toBeHidden();
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ first: 'no' }));
  });

  test('the callback form page hides a field asked for by an empty answer with the field it reads', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formchainempty', {
      schema: {
        type: 'object',
        properties: {
          first: { type: 'string', enum: ['yes', 'no'] },
          second: { type: 'string', visibleWhen: { field: 'first', equals: 'yes' } },
          third: { type: 'string', visibleWhen: { field: 'second', equals: null } },
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await choice(page, 'first', 'yes').check();
    await field(page, 'third').fill('y');
    await choice(page, 'first', 'no').check();
    await expect(field(page, 'second')).toBeHidden();
    await expect(field(page, 'third')).toBeHidden();
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ first: 'no' }));
  });

  test('the callback form page hides fields that read a hidden date range from another page', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formrangeread', {
      schema: {
        type: 'object',
        properties: {
          mode: { type: 'string', enum: ['yes', 'no'] },
          start: { type: 'string', format: 'date', visibleWhen: { field: 'mode', equals: 'yes' } },
          end: {
            type: 'string',
            format: 'date',
            rangeStart: 'start',
            visibleWhen: { field: 'mode', equals: 'yes' },
          },
          at: {
            type: 'string',
            format: 'time',
            timeOf: 'start',
            visibleWhen: { field: 'mode', equals: 'yes' },
          },
          note: { type: 'string', visibleWhen: { field: 'end', notEmpty: true } },
          memo: { type: 'string', visibleWhen: { field: 'at', notEmpty: true } },
          last: { type: 'string' },
        },
      },
      pages: [
        fieldsPage('One', 'mode', 'start', 'end', 'at'),
        fieldsPage('Two', 'note', 'memo', 'last'),
      ],
    });
    await gotoCallbackPage(page, ticket);
    // One control for the pair and its time, so neither field read below has a row of its own.
    await expect(page.locator('fieldset.daterange')).toHaveCount(1);
    await choice(page, 'mode', 'yes').check();
    await field(page, 'start').fill('2027-01-01');
    await field(page, 'end').fill('2027-01-02');
    await field(page, 'at').fill('09:00');
    await press(page, 'Next');
    await field(page, 'note').fill('x');
    await field(page, 'memo').fill('y');
    await field(page, 'last').fill('z');
    await press(page, 'Back');
    await choice(page, 'mode', 'no').check();
    await press(page, 'Next');
    await expect(field(page, 'note')).toBeHidden();
    await expect(field(page, 'memo')).toBeHidden();
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ mode: 'no', last: 'z' }));
  });

  test('the callback form page sends a 17-digit integer as typed', async ({ page, request }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formdigits', {
      schema: { type: 'object', properties: { reference: { type: 'integer' } } },
    });
    await gotoCallbackPage(page, ticket);
    await field(page, 'reference').fill('12345678901234567');
    await press(page, 'Submit');
    // Read as text: this process's own JSON numbers would round the digits.
    const reply = await answered;
    expect(reply.status()).toBe(200);
    expect(await reply.text()).toMatch(/"reference":\s*12345678901234567\b/);
  });

  test('the callback form page leaves a pattern the browser misreads to the server', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formdialect', {
      schema: {
        type: 'object',
        properties: {
          code: { type: 'string', pattern: '\\A[0-9]{4}\\Z' },
          word: { type: 'string', pattern: '^\\w+$' },
        },
      },
    });
    await gotoCallbackPage(page, ticket);
    await field(page, 'code').fill('12a4');
    await field(page, 'word').fill('José');
    await press(page, 'Submit');
    await expect(fieldError(page, 'code')).toHaveText('This value is not in the expected form');
    await field(page, 'code').fill('1234');
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ code: '1234', word: 'José' }));
  });

  test('the callback form page refuses a half-typed date', async ({ page, request }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formhalfdate', {
      schema: { type: 'object', properties: { day: { type: 'string', format: 'date' } } },
    });
    await gotoCallbackPage(page, ticket);
    await field(page, 'day').focus();
    await page.keyboard.type('05');
    await press(page, 'Submit');
    await expect(fieldError(page, 'day')).toHaveText(
      'Invalid submission, please check your answers.',
    );
    await field(page, 'day').fill('2026-05-01');
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(answered200({ day: '2026-05-01' }));
  });

  test('the callback form page takes fields named as built-in members', async ({
    page,
    request,
  }) => {
    const { ticket, answered } = await openCallbackForm(page, request, 'formnames', {
      schema: {
        type: 'object',
        properties: {
          constructor: { type: 'array', items: { type: 'string', enum: ['a', 'b'] } },
          getAttribute: { type: 'string', enum: ['a', 'b'] },
        },
      },
      pages: [fieldsPage('One', 'constructor', 'getAttribute'), REVIEW_PAGE],
    });
    await gotoCallbackPage(page, ticket);
    await choice(page, 'constructor', 'a').check();
    await choice(page, 'getAttribute', 'b').check();
    await press(page, 'Next');
    await expect(page.locator('[data-readback] dd')).toHaveText(['a', 'b']);
    await press(page, 'Submit');
    expect(await askResult(answered)).toEqual(
      answered200({ constructor: ['a'], getAttribute: 'b' }),
    );
  });

  // The page's reaction replies are answered by the test itself, so their order and delay are its
  // own; the parked form and the answer door are the real ones.
  test.describe('with a reacting form', { tag: needs('probe-tools') }, () => {
    /** One reaction the page sent: its body as posted, and the reply to give it. */
    interface SentReaction {
      body: string;
      update: (update: Record<string, unknown>) => Promise<void>;
      fail: () => Promise<void>;
    }

    /** A reacting form open in the page: its id, the reactions sent and the answers posted so far. */
    interface ReactingForm {
      interactionId: string;
      reactions: SentReaction[];
      answers: unknown[];
    }

    async function openReactingForm(
      page: Page,
      request: APIRequestContext,
      prefix: string,
      form: { schema: unknown; pages: unknown[]; reactions: Record<string, unknown> },
    ): Promise<ReactingForm> {
      const recipient = await registerWebVisitor(page, prefix);
      const parked = await request.post('/api/run-tool', {
        headers: apiHeaders(),
        timeout: 30_000,
        data: {
          tool_name: 'e2e_reacting_form_ask',
          arguments: {
            question: uniq(`${prefix}_q`),
            channel: 'web',
            recipient,
            reaction_tool: 'e2e_form_image_reaction',
            expiry_seconds: 120,
            ...form,
          },
        },
      });
      expect(parked.status(), await parked.text()).toBe(200);
      const { interaction_id: interactionId } = (
        (await parked.json()) as { data: { result: { interaction_id: string } } }
      ).data.result;
      const ticket = await resolveCallbackTicket(interactionId);
      const reactions: SentReaction[] = [];
      const answers: unknown[] = [];
      await page.route(`**/api/interactions/callback/${ticket}/react`, (route) => {
        const reply = (status: number, json: unknown) => route.fulfill({ status, json });
        reactions.push({
          body: route.request().postData() ?? '',
          update: (update) => reply(200, { data: { update } }),
          fail: () => reply(502, { error: 'the update failed' }),
        });
      });
      page.on('request', (req) => {
        if (req.method() === 'POST' && req.url().endsWith(`/api/interactions/callback/${ticket}`)) {
          answers.push((req.postDataJSON() as { answer: unknown }).answer);
        }
      });
      await gotoCallbackPage(page, ticket);
      return { interactionId, reactions, answers };
    }

    /** Reaction number `n` (from 0), once the page has sent it. */
    async function sent(form: ReactingForm, n: number): Promise<SentReaction> {
      await expect.poll(() => form.reactions.length).toBeGreaterThan(n);
      const reaction = form.reactions[n];
      assert(reaction, `the page sent reaction ${String(n)}`);
      return reaction;
    }

    const TWO_FIELDS = {
      type: 'object',
      properties: { source: { type: 'string' }, total: { type: 'string' } },
    };
    const SUBMITTED = 'Your response has been submitted.';

    test('the callback form page turns to the page of the field the submit check refuses', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactrefuse', {
        schema: TWO_FIELDS,
        pages: [fieldsPage('One', 'source'), fieldsPage('Two', 'total')],
        reactions: { submitted: true },
      });
      await press(page, 'Next');
      await press(page, 'Submit');
      await (await sent(form, 0)).update({ errors: { source: 'Already taken' } });
      await expect(shownStep(page)).toHaveText('One');
      await expect(fieldError(page, 'source')).toHaveText('Already taken');
      expect(form.answers).toEqual([]);
      await press(page, 'Next');
      await press(page, 'Submit');
      await (await sent(form, 1)).update({});
      await expect(page.getByText(SUBMITTED)).toBeVisible();
    });

    test('the callback form page turns one page for a double press of Next', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactdouble', {
        schema: {
          type: 'object',
          properties: { ...TWO_FIELDS.properties, last: { type: 'string' } },
        },
        pages: [
          fieldsPage('One', 'source'),
          fieldsPage('Two', 'total'),
          fieldsPage('Three', 'last'),
        ],
        reactions: { page_advanced: ['One'] },
      });
      await page.getByRole('button', { name: 'Next' }).dblclick();
      await (await sent(form, 0)).update({});
      await expect(shownStep(page)).toHaveText('Two');
      expect(form.reactions).toHaveLength(1);
    });

    test('the callback form page keeps an edit made while a reaction was on its way', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactlate', {
        schema: TWO_FIELDS,
        pages: [fieldsPage('One', 'source', 'total'), REVIEW_PAGE],
        reactions: { field_changed: ['source'] },
      });
      await change(page, 'source', '1');
      await field(page, 'total').fill('mine');
      await (
        await sent(form, 0)
      ).update({ values: { total: 'computed' }, errors: { source: 'seen' } });
      await expect(fieldError(page, 'source')).toHaveText('seen');
      await expect(field(page, 'total')).toHaveValue('mine');

      // A review shown before the reply arrives is drawn again with what the reply changed.
      await change(page, 'source', '2');
      await press(page, 'Next');
      await expect(page.locator('[data-readback] dd')).toHaveText(['2', 'mine']);
      await (await sent(form, 1)).update({ values: { total: 'computed' } });
      await expect(page.locator('[data-readback] dd')).toHaveText(['2', 'computed']);
    });

    test('the callback form page sends the answer once the reaction in flight is answered', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactwait', {
        schema: TWO_FIELDS,
        pages: [fieldsPage('One', 'source', 'total')],
        reactions: { field_changed: ['source'] },
      });
      await change(page, 'source', '2');
      await press(page, 'Submit');
      const reaction = await sent(form, 0);
      expect(form.answers).toEqual([]);
      await reaction.update({ values: { total: '20' } });
      await expect(page.getByText(SUBMITTED)).toBeVisible();
      expect(form.answers).toEqual([{ source: '2', total: '20' }]);
    });

    test('the callback form page shows the latest reaction whatever order the replies arrive in', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactorder', {
        schema: {
          type: 'object',
          properties: { source: { type: 'string' }, slot: { type: 'string', enum: ['none'] } },
        },
        pages: [fieldsPage('One', 'source', 'slot')],
        reactions: { field_changed: ['source'], submitted: true, choices: ['slot'] },
      });
      await change(page, 'source', '1');
      const first = await sent(form, 0);
      await change(page, 'source', '2');
      const second = await sent(form, 1);
      await second.update({ options: { slot: [{ value: 'two' }] } });
      await expect(choice(page, 'slot', 'two')).toBeVisible();
      const arrived = page.waitForResponse((res) => res.url().endsWith('/react'));
      await first.update({ options: { slot: [{ value: 'one' }] } });
      await (await arrived).finished();
      await expect(choice(page, 'slot', 'two')).toBeVisible();
      await expect(choice(page, 'slot', 'one')).toHaveCount(0);
    });

    test('the callback form page drops the could-not-update line once an update works', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactrecover', {
        schema: TWO_FIELDS,
        pages: [fieldsPage('One', 'source', 'total')],
        reactions: { field_changed: ['source'] },
      });
      await change(page, 'source', '1');
      await (await sent(form, 0)).fail();
      await expect(page.locator('#err')).toHaveText(
        'Sorry, this form could not be updated right now. Please try again.',
      );
      await change(page, 'source', '2');
      await (await sent(form, 1)).update({ values: { total: '20' } });
      await expect(field(page, 'total')).toHaveValue('20');
      await expect(page.locator('#err')).toHaveText('');
    });

    test('the callback form page draws the choices of a list field that had none', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactchoices', {
        schema: {
          type: 'object',
          required: ['slots'],
          properties: {
            source: { type: 'string' },
            slots: {
              type: 'array',
              items: { type: 'string' },
              title: 'Slots',
              description: 'Free ones',
            },
          },
        },
        pages: [fieldsPage('One', 'source', 'slots')],
        reactions: { field_changed: ['source'], submitted: true, choices: ['slots'] },
      });
      await change(page, 'source', '1');
      await (
        await sent(form, 0)
      ).update({ options: { slots: [{ value: 's9', label: 'Nine' }, { value: 's10' }] } });
      const group = page.getByRole('group', { name: 'Slots' });
      await expect(group.getByRole('checkbox')).toHaveCount(2);
      await expect(group.getByText('Free ones')).toBeVisible();
      await press(page, 'Submit');
      await expect(page.locator('#err')).toHaveText('Choose at least 1 option');
      await group.getByLabel('Nine').check();
      await press(page, 'Submit');
      await (await sent(form, 1)).update({});
      await expect(page.getByText(SUBMITTED)).toBeVisible();
      expect(form.answers).toEqual([{ source: '1', slots: ['s9'] }]);
    });

    test('the callback form page sends a 17-digit integer as typed in a reaction', async ({
      page,
      request,
    }) => {
      const form = await openReactingForm(page, request, 'reactdigits', {
        schema: { type: 'object', properties: { reference: { type: 'integer' } } },
        pages: [fieldsPage('One', 'reference')],
        reactions: { field_changed: ['reference'] },
      });
      await change(page, 'reference', '12345678901234567');
      expect((await sent(form, 0)).body).toContain('"reference":12345678901234567}');
    });

    test('the callback form page says that a question withdrawn while it was open is closed', async ({
      page,
      request,
    }) => {
      const CLOSED = 'This question is closed and takes no more answers.';
      const form = await openReactingForm(page, request, 'reactclosed', {
        schema: TWO_FIELDS,
        pages: [fieldsPage('One', 'source', 'total')],
        reactions: { field_changed: ['source'] },
      });
      const cancelled = await request.post(`/api/interactions/${form.interactionId}/cancel`, {
        headers: apiHeaders(),
        data: {},
      });
      expect(cancelled.status(), await cancelled.text()).toBe(200);
      await press(page, 'Submit');
      await expect(page.locator('#err')).toHaveText(CLOSED);

      // The page's own line is the whole of what is said, whatever the door told.
      await page.route(/\/api\/interactions\/callback\/[^/]+$/, (route) =>
        route.fulfill({ status: 409, json: { error: 'the ask was withdrawn (cancelled)' } }),
      );
      await press(page, 'Submit');
      await expect(page.locator('#err')).toHaveText(CLOSED);
    });
  });
});
