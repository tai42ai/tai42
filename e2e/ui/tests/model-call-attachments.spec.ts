/**
 * The run panel's attach control on the `model_call` tool's `input.attachments` field.
 *
 * The Tools page lists `model_call` and opens its run panel. An image uploaded through "Attach" runs
 * `model_call` with it: the scripted model receives the image as an image part. A file of a type the
 * media door refuses shows its chip failed, the door's refusal as the chip's alert, and both run
 * buttons stay disabled. An image URL and a stored file's id typed into "Image URL or stored file"
 * are added after the uploaded image as chips saying which is which, and the run sends them as
 * `{url}` and `{file}` after the uploaded id. An `ftp://` link is refused with its line, the run
 * buttons disabled while it shows. Both run buttons are disabled while an upload is in flight.
 */
import assert from 'node:assert/strict';

import { expect, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { apiHeaders, LLM_PORT, seedCredential, uniq } from './helpers';

test.describe('', { tag: needs('helper:llm', 'mutable') }, () => {
  const LLM = `http://127.0.0.1:${String(LLM_PORT)}`;

  // One transparent pixel.
  const PIXEL = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==',
    'base64',
  );

  const URL_REFUSAL = "Type an image's http or https link or its data: URI, or a stored file's id.";

  interface ChatRequest {
    messages: { role: string; content: string | { type: string; image_url?: { url: string } }[] }[];
  }

  async function scriptModel(page: Page, answer: string): Promise<void> {
    const reset = await page.request.post(`${LLM}/_reset`);
    expect(reset.status()).toBe(200);
    const scripted = await page.request.post(`${LLM}/_script`, {
      data: { turns: [{ content: answer }] },
    });
    expect(scripted.status()).toBe(200);
  }

  async function lastUserImages(page: Page): Promise<string[]> {
    const recorded = (await (await page.request.get(`${LLM}/_requests`)).json()) as {
      requests: ChatRequest[];
    };
    const last = recorded.requests.at(-1);
    assert(last, 'the model received a request');
    const users = last.messages.filter((message) => message.role === 'user');
    const content = users.at(-1)?.content;
    if (!Array.isArray(content)) return [];
    return content.flatMap((part) =>
      part.type === 'image_url' && part.image_url ? [part.image_url.url] : [],
    );
  }

  async function attach(page: Page, name: string, mimeType: string, buffer: Buffer): Promise<void> {
    const chooser = page.waitForEvent('filechooser');
    await page.getByRole('button', { name: 'Attach', exact: true }).click();
    await (await chooser).setFiles({ name, mimeType, buffer });
  }

  function chip(page: Page, name: string) {
    return page.getByRole('listitem').filter({ has: page.getByTitle(name, { exact: true }) });
  }

  function runButtons(page: Page) {
    return [
      page.getByRole('button', { name: 'Run', exact: true }),
      page.getByRole('button', { name: 'Run in background' }),
    ];
  }

  test('the Tools page lists model_call and opens it', async ({ page }) => {
    await seedCredential(page);
    await page.goto('/tools');

    await page.getByPlaceholder('Filter by name').fill('model_call');
    await page.getByRole('link', { name: 'Open tool model_call', exact: true }).click();

    await expect(page).toHaveURL(/[?&]tool=model_call(&|$)/);
    await expect(page.getByRole('button', { name: 'Attach', exact: true })).toBeVisible();
  });

  test('an uploaded image runs model_call with it', async ({ page }) => {
    const answer = uniq('a-pixel');
    await scriptModel(page, answer);
    await seedCredential(page);
    await page.goto('/tools?tool=model_call');

    await attach(page, 'pixel.png', 'image/png', PIXEL);
    await expect(chip(page, 'pixel.png')).toContainText('image');
    await page.getByRole('button', { name: 'Run', exact: true }).click();

    await expect(page.getByText(answer)).toBeVisible();
    expect(await lastUserImages(page)).toEqual([
      `data:image/png;base64,${PIXEL.toString('base64')}`,
    ]);
  });

  test('a refused type shows its chip failed and the run buttons disabled', async ({ page }) => {
    await seedCredential(page);
    await page.goto('/tools?tool=model_call');

    await attach(
      page,
      'blob.bin',
      'application/x-e2e-blob',
      Buffer.from(Array.from({ length: 63 }, (_, i) => i + 1)),
    );

    await expect(chip(page, 'blob.bin').getByRole('alert')).toHaveText(
      'application/x-e2e-blob is not an accepted media type',
    );
    for (const button of runButtons(page)) await expect(button).toBeDisabled();
  });

  test('typed entries follow the upload as {url} and {file}, and an ftp link is refused', async ({
    page,
    request,
  }) => {
    const answer = uniq('typed');
    const imageUrl = 'https://images.example.com/cat.png';
    const resourceId = `${uniq('stored-photo')}.png`;
    const stored = await request.post('/api/storage/resources', {
      headers: apiHeaders(),
      data: { id: resourceId, content_base64: PIXEL.toString('base64') },
    });
    expect(stored.status(), await stored.text()).toBe(200);
    await scriptModel(page, answer);
    await seedCredential(page);
    await page.goto('/tools?tool=model_call');

    await attach(page, 'pixel.png', 'image/png', PIXEL);
    const entry = page.getByRole('textbox', { name: 'Image URL or stored file' });
    await entry.fill('ftp://images.example.com/cat.png');
    await entry.press('Enter');
    await expect(page.getByText(URL_REFUSAL)).toBeVisible();
    await expect(entry).toHaveAttribute('aria-invalid', 'true');
    for (const button of runButtons(page)) await expect(button).toBeDisabled();

    await entry.fill(imageUrl);
    await entry.press('Enter');
    await entry.fill(resourceId);
    await entry.press('Enter');
    await expect(entry).toBeFocused();
    await expect(chip(page, imageUrl)).toContainText('Image URL');
    await expect(chip(page, resourceId)).toContainText('Stored file');
    await expect(page.getByRole('button', { name: `Remove ${imageUrl}` })).toBeVisible();

    await page.getByRole('button', { name: 'Run', exact: true }).click();
    await expect(page.getByText(answer)).toBeVisible();
    expect(await lastUserImages(page)).toEqual([
      `data:image/png;base64,${PIXEL.toString('base64')}`,
      imageUrl,
      `data:image/png;base64,${PIXEL.toString('base64')}`,
    ]);
  });

  test('both run buttons are disabled while an upload is in flight', async ({ page }) => {
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.route('**/api/media', async (route) => {
      await held;
      await route.continue();
    });
    await seedCredential(page);
    await page.goto('/tools?tool=model_call');

    await attach(page, 'pixel.png', 'image/png', PIXEL);
    await expect(chip(page, 'pixel.png')).toContainText('Uploading…');
    for (const button of runButtons(page)) await expect(button).toBeDisabled();

    release();
    for (const button of runButtons(page)) await expect(button).toBeEnabled();
  });
});
