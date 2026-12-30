/**
 * The three settings calls over a fake host request: each builds its path on the given mount
 * base (the identity encoded once), sends its method and body, and hands the request the
 * door's own schema. The read answers `null` for the door's 404 (no settings of its own) and lets
 * every other failure through.
 */
import { describe, expect, it, vi } from 'vitest';

import { clearChatSettings, getChatSettings, replaceChatSettings } from './chat-settings-client';
import { chatSettings, chatSettingsCleared } from './chat-settings-schemas';
import type { ApiRequest } from './gate-client';

function fakeRequest(answer: unknown) {
  const request = vi.fn().mockResolvedValue(answer);
  return { request: request as unknown as ApiRequest, spy: request };
}

function failingRequest(error: Error) {
  return vi.fn().mockRejectedValue(error) as unknown as ApiRequest;
}

function apiError(message: string, status: number): Error {
  return Object.assign(new Error(message), { name: 'ApiError', status });
}

describe('chat settings client', () => {
  it('reads the settings under the base with the settings schema', async () => {
    const { request, spy } = fakeRequest({ media: { max_image_bytes: 1024 } });
    expect(await getChatSettings(request, '/api/chat-alt', 'a/b c')).toEqual({
      media: { max_image_bytes: 1024 },
    });
    expect(spy).toHaveBeenCalledWith('/api/chat-alt/settings/a%2Fb%20c', chatSettings, {
      signal: undefined,
    });
  });

  it('reads no settings as null when the door answers 404', async () => {
    const request = failingRequest(apiError('no settings are set for this web route', 404));
    expect(await getChatSettings(request, '/api/channels/web', 'id')).toBeNull();
  });

  it.each([
    ['another status', apiError('boom', 500)],
    ['a non-api error', new Error('network down')],
  ])('lets a read failure through (%s)', async (_label, error) => {
    await expect(getChatSettings(failingRequest(error), '/api/channels/web', 'id')).rejects.toBe(
      error,
    );
  });

  it('replaces the whole settings object with a PUT', async () => {
    const settings = { page_title: 'Help', media: { image_mime_allowlist: ['image/png'] } };
    const { request, spy } = fakeRequest(settings);
    await replaceChatSettings(request, '/api/channels/web', 'id', settings);
    expect(spy).toHaveBeenCalledWith('/api/channels/web/settings/id', chatSettings, {
      method: 'PUT',
      body: settings,
    });
  });

  it('clears the settings with a DELETE', async () => {
    const { request, spy } = fakeRequest({ status: 'cleared' });
    await clearChatSettings(request, '/api/channels/web', 'id');
    expect(spy).toHaveBeenCalledWith('/api/channels/web/settings/id', chatSettingsCleared, {
      method: 'DELETE',
    });
  });
});
