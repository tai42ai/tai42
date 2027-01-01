/**
 * The sign-up pages the WhatsApp and Telegram channels serve, in a real browser: every line and
 * state of each, its one control pressed by keyboard, in the reader's light and dark theme, and the
 * address each sends the browser on to.
 *
 * The vendors' side is played by request interception. Meta's script is a stand-in whose dialog is a
 * frame of Meta's own origin, so the page's origin check meets a real one. The Telegram page's first
 * read of its status is the deployment's own answer; the steps made in the chat are played over it.
 * The leaving for the callback page is aborted: the page stays drawn, its last line readable.
 */
import { expect, type Frame, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

const declared = needs(
  'kind:channels:whatsapp',
  'kind:channels:telegram',
  'setting:CHANNEL_WHATSAPP_APP_ID',
  'setting:CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID',
  'setting:CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN',
);

test.describe('', { tag: declared }, () => {
  const THEMES = ['light', 'dark'] as const;
  const NOT_FINISHED = 'The connect did not finish. Start again from the Connectors screen.';
  const CALLBACK_PATH = '/oauth-bridge.html';
  const WHATSAPP_PAGE = '/api/channels/whatsapp/signup';
  const TELEGRAM_PAGE = '/api/channels/telegram/signup';
  /** The flow's state, whose characters an address must escape. */
  const STATE = 'flow+state/1=';

  const pageAddress = (path: string, operation = 'connect'): string =>
    `${path}?${new URLSearchParams({ state: STATE, operation }).toString()}`;

  const statusLine = (page: Page) => page.getByRole('status');
  const controls = (page: Page) => page.locator('a, button, input, select, textarea');

  /** Abort the leaving for the callback page; the answer waits for the address it leaves for. */
  async function holdCallbackPage(page: Page): Promise<() => Promise<URL>> {
    let arrive: (address: URL) => void = () => undefined;
    const sentTo = new Promise<URL>((resolve) => {
      arrive = resolve;
    });
    await page.route(
      ({ pathname }) => pathname === CALLBACK_PATH,
      async (route) => {
        arrive(new URL(route.request().url()));
        // Playwright reads nothing from a page whose navigation is still open.
        await route.abort('aborted');
      },
    );
    return () => sentTo;
  }

  /** The page at `path` is drawn in the reader's theme: the browser's own colours, light and dark. */
  async function expectBothThemes(page: Page, path: string): Promise<void> {
    await page.emulateMedia({ colorScheme: 'light' });
    await page.goto(pageAddress(path));
    await expect(page.locator('html')).toHaveCSS('color-scheme', 'light dark');
    const light = await page.screenshot();
    await page.emulateMedia({ colorScheme: 'dark' });
    expect((await page.screenshot()).equals(light)).toBe(false);
  }

  test.describe('the WhatsApp page', () => {
    const META_SDK_ADDRESS = 'https://connect.facebook.net/en_US/sdk.js';
    const META_DIALOG_ADDRESS = 'https://www.facebook.com/e2e-dialog';

    /** What Meta's stand-in script leaves on the page: its calls' arguments, the login's callback and
     * how many messages reached the page, counted after the page's own listener. */
    interface MetaWindow extends Window {
      metaInit: unknown;
      metaLogin: unknown;
      metaAnswer: (response: unknown) => void;
      metaMessages: number;
    }

    const META_SDK = `
      window.metaMessages = 0;
      window.addEventListener('message', () => { window.metaMessages += 1; });
      window.FB = {
        init: (options) => { window.metaInit = options; },
        login: (answer, options) => {
          window.metaLogin = options;
          window.metaAnswer = answer;
          const dialog = document.createElement('iframe');
          dialog.src = '${META_DIALOG_ADDRESS}';
          document.body.append(dialog);
        },
      };
      window.fbAsyncInit();
    `;

    async function playMeta(page: Page): Promise<void> {
      await page.route(META_SDK_ADDRESS, (route) =>
        route.fulfill({ contentType: 'text/javascript', body: META_SDK }),
      );
      await page.route(META_DIALOG_ADDRESS, (route) =>
        route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Dialog</title>' }),
      );
    }

    /** Open the page with Meta's script loaded. */
    async function openPage(page: Page, operation?: string): Promise<void> {
      await playMeta(page);
      await page.goto(pageAddress(WHATSAPP_PAGE, operation));
      const init = await page.evaluate(() => (window as unknown as MetaWindow).metaInit);
      expect(init).toMatchObject({ appId: '900000000000001' });
    }

    /** Press the page's button with `key`; the dialog it opens. */
    async function openDialog(page: Page, key: 'Enter' | 'Space'): Promise<Frame> {
      const button = page.getByRole('button', { name: 'Continue with Meta', exact: true });
      await button.focus();
      await expect(button).toBeFocused();
      const opened = page.waitForEvent(
        'framenavigated',
        (frame) => frame.url() === META_DIALOG_ADDRESS,
      );
      await page.keyboard.press(key);
      const dialog = await opened;
      await expect(statusLine(page)).toHaveText('Waiting for Meta…');
      return dialog;
    }

    /** The dialog tells the page `event`, as Meta's posts its session's. */
    async function tell(
      dialog: Frame,
      event: string,
      data: Record<string, unknown>,
    ): Promise<void> {
      const message = JSON.stringify({ type: 'WA_EMBEDDED_SIGNUP', event, data });
      await dialog.evaluate((text) => {
        window.parent.postMessage(text, '*');
      }, message);
    }

    /** Meta's script answers the page's login call. */
    async function answerLogin(page: Page, response: Record<string, unknown>): Promise<void> {
      await page.evaluate((answer) => {
        (window as unknown as MetaWindow).metaAnswer(answer);
      }, response);
    }

    const NUMBER = { phone_number_id: '1110001', messaging_account_ids: ['2220001', '2220002'] };
    const SENT_ON = {
      state: STATE,
      code: 'code-1',
      phone_number_id: '1110001',
      messaging_account_ids: '2220001,2220002',
    };

    test("is drawn in the reader's theme", async ({ page }) => {
      await playMeta(page);
      await expectBothThemes(page, WHATSAPP_PAGE);
    });

    for (const colorScheme of THEMES) {
      test.describe(`in the ${colorScheme} theme`, () => {
        test.use({ colorScheme });

        test('says what to do and offers one control', async ({ page }) => {
          await openPage(page);
          await expect(page).toHaveTitle('Connect a WhatsApp number');
          await expect(
            page.getByRole('heading', { name: 'Connect a WhatsApp number', level: 1 }),
          ).toBeVisible();
          await expect(
            page.getByText(
              'Sign in with Meta, pick the number and finish the dialog. The number connects to this ' +
                'deployment when the dialog finishes. A number still in use in the WhatsApp Business app ' +
                'cannot connect: take it out of the app first.',
              { exact: true },
            ),
          ).toBeVisible();
          await expect(controls(page)).toHaveText(['Continue with Meta']);
          await expect(statusLine(page)).toBeEmpty();
        });

        test('sends the browser on with the number, then the code', async ({ page }) => {
          const sentTo = await holdCallbackPage(page);
          await openPage(page);
          const dialog = await openDialog(page, 'Enter');
          expect(await page.evaluate(() => (window as unknown as MetaWindow).metaLogin)).toEqual({
            config_id: '900000000000002',
            response_type: 'code',
            override_default_response_type: true,
            extras: {
              version: 'v5',
              features: [{ name: 'whatsapp_business_app_onboarding', enabled: false }],
            },
          });
          await tell(dialog, 'FINISH', NUMBER);
          await page.waitForFunction(() => (window as unknown as MetaWindow).metaMessages === 1);
          await expect(statusLine(page)).toHaveText('Waiting for Meta…');
          await answerLogin(page, { authResponse: { code: 'code-1' } });
          expect(Object.fromEntries((await sentTo()).searchParams)).toEqual(SENT_ON);
        });

        test('sends the browser on with the code, then the number, at a reconnect too', async ({
          page,
        }) => {
          const sentTo = await holdCallbackPage(page);
          await openPage(page, 'reconnect');
          const dialog = await openDialog(page, 'Space');
          await answerLogin(page, { authResponse: { code: 'code-1' } });
          await expect(statusLine(page)).toHaveText('Waiting for Meta…');
          await tell(dialog, 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING', NUMBER);
          expect(Object.fromEntries((await sentTo()).searchParams)).toEqual(SENT_ON);
        });

        test('says the connect did not finish where the dialog is left at a step', async ({
          page,
        }) => {
          await openPage(page);
          const dialog = await openDialog(page, 'Enter');
          await tell(dialog, 'CANCEL', { current_step: 'PHONE_NUMBER_SETUP' });
          await expect(statusLine(page)).toHaveText(NOT_FINISHED);
        });

        test('says the connect did not finish where the login ends without a code', async ({
          page,
        }) => {
          await openPage(page);
          await openDialog(page, 'Enter');
          await answerLogin(page, { authResponse: null, status: 'unknown' });
          await expect(statusLine(page)).toHaveText(NOT_FINISHED);
        });

        test("says the connect did not finish where Meta's script does not load", async ({
          page,
        }) => {
          await page.route(META_SDK_ADDRESS, (route) => route.abort());
          await page.goto(pageAddress(WHATSAPP_PAGE));
          await expect(statusLine(page)).toHaveText(NOT_FINISHED);
        });

        test('says the connect did not finish where it is opened with no flow', async ({
          page,
        }) => {
          await playMeta(page);
          await page.goto(WHATSAPP_PAGE);
          await expect(statusLine(page)).toHaveText(NOT_FINISHED);
        });
      });
    }
  });

  test.describe('the Telegram page', () => {
    const TITLE = 'Connect a Telegram bot';
    /** The manager bot's chat, opened with the ticket the page minted. */
    const CHAT_ADDRESS = /^https:\/\/t\.me\/e2e_9900000001_bot\?start=([A-Za-z0-9_-]{22})$/;
    const isStatus = ({ pathname }: URL): boolean =>
      pathname.startsWith('/api/channels/telegram/signup/status/');

    interface StatusAnswer {
      readonly status: number;
      readonly json: unknown;
    }

    /** Answer the page's reads of its status with `answer` from now on. */
    async function playStatus(page: Page, answer: StatusAnswer): Promise<void> {
      await page.unroute(isStatus);
      await page.route(isStatus, (route) => route.fulfill(answer));
    }

    const step = (data: Record<string, string>): StatusAnswer => ({ status: 200, json: { data } });

    /** Open the page and press its link; the ticket its chat was opened with. */
    async function openChat(page: Page): Promise<string> {
      await page
        .context()
        .route('https://t.me/**', (route) =>
          route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Chat</title>' }),
        );
      await page.goto(pageAddress(TELEGRAM_PAGE));
      const link = page.getByRole('link', { name: 'Open Telegram', exact: true });
      await expect(link).toHaveAttribute('href', CHAT_ADDRESS);
      const address = String(await link.getAttribute('href'));
      await link.focus();
      await expect(link).toBeFocused();
      const opened = page.waitForEvent('popup');
      const firstRead = page.waitForResponse((response) => isStatus(new URL(response.url())));
      await page.keyboard.press('Enter');
      const chat = await opened;
      await chat.waitForURL(address);
      await chat.close();
      const read = await firstRead;
      expect(read.status(), await read.text()).toBe(200);
      expect(await read.json()).toEqual({ data: { step: 'opened' } });
      await expect(statusLine(page)).toHaveText('Waiting for Telegram…');
      return String(CHAT_ADDRESS.exec(address)?.[1]);
    }

    test("is drawn in the reader's theme", async ({ page }) => {
      await expectBothThemes(page, TELEGRAM_PAGE);
    });

    for (const colorScheme of THEMES) {
      test.describe(`in the ${colorScheme} theme`, () => {
        test.use({ colorScheme });

        test('says what to do and offers one control', async ({ page }) => {
          await page.goto(pageAddress(TELEGRAM_PAGE));
          await expect(page).toHaveTitle(TITLE);
          await expect(page.getByRole('heading', { name: TITLE, level: 1 })).toBeVisible();
          await expect(
            page.getByText(
              'Open Telegram, press Start, then tap Create my bot. The bot connects to this ' +
                'deployment when Telegram confirms it.',
              { exact: true },
            ),
          ).toBeVisible();
          await expect(controls(page)).toHaveText(['Open Telegram']);
          await expect(statusLine(page)).toBeEmpty();
        });

        test('follows the chat to the created bot and sends the browser on', async ({ page }) => {
          const sentTo = await holdCallbackPage(page);
          const ticket = await openChat(page);
          await playStatus(page, step({ step: 'started' }));
          await expect(statusLine(page)).toHaveText(
            'Telegram opened. Tap Create my bot in the chat.',
          );
          await playStatus(page, step({ step: 'created', username: 'e2e_made_bot' }));
          await expect(statusLine(page)).toHaveText(
            'Your bot @e2e_made_bot is created. Finishing…',
          );
          expect(Object.fromEntries((await sentTo()).searchParams)).toEqual({
            state: STATE,
            code: ticket,
          });
        });

        test('says the connect did not finish once its ticket is gone', async ({ page }) => {
          await openChat(page);
          await playStatus(page, { status: 404, json: { error: 'the link expired' } });
          await expect(statusLine(page)).toHaveText(NOT_FINISHED);
        });

        test('says the connect did not finish where it is opened with no flow, and offers no link', async ({
          page,
        }) => {
          await page.goto(TELEGRAM_PAGE);
          await expect(page.getByRole('heading', { name: TITLE, level: 1 })).toBeVisible();
          await expect(statusLine(page)).toHaveText(NOT_FINISHED);
          await expect(controls(page)).toHaveCount(0);
        });

        test('sends the browser on at once at a reconnect', async ({ page }) => {
          const sentTo = await holdCallbackPage(page);
          // The page leaves while it loads, so its load is not waited for.
          await page.goto(pageAddress(TELEGRAM_PAGE, 'reconnect'), { waitUntil: 'commit' });
          await expect(statusLine(page)).toHaveText(
            "Fetching the bot's token from the manager bot…",
          );
          await expect(controls(page)).toHaveCount(0);
          const { searchParams } = await sentTo();
          expect(Object.fromEntries(searchParams)).toEqual({
            state: STATE,
            code: expect.stringMatching(/^[A-Za-z0-9_-]{22}$/) as unknown,
          });
        });
      });
    }
  });
});
