/**
 * The three settings calls, over the host's authed request (`useApi().request`) and the
 * channel item's mount base captured at register. Plain functions taking the request
 * function first, so they are callable outside a component.
 */
import { type ChatSettings, chatSettings, chatSettingsCleared } from './chat-settings-schemas';
import { nullWhereNotFound } from './door-refusals';
import type { ApiRequest } from './gate-client';

/** The path the settings doors live under. */
export function settingsPrefix(base: string): string {
  return `${base}/settings`;
}

function settingsPath(base: string, identity: string): string {
  return `${settingsPrefix(base)}/${encodeURIComponent(identity)}`;
}

/** Read the chat's own settings; `null` when the chat set none (the door answers 404).
 *  Every other failure propagates. */
export function getChatSettings(
  request: ApiRequest,
  base: string,
  identity: string,
  signal?: AbortSignal,
): Promise<ChatSettings | null> {
  return nullWhereNotFound(request(settingsPath(base, identity), chatSettings, { signal }));
}

/** Replace the chat's whole settings object; the answer is what is now stored. */
export function replaceChatSettings(
  request: ApiRequest,
  base: string,
  identity: string,
  settings: ChatSettings,
) {
  return request(settingsPath(base, identity), chatSettings, { method: 'PUT', body: settings });
}

/** Clear the chat's own settings, so the installation's values apply. */
export function clearChatSettings(request: ApiRequest, base: string, identity: string) {
  return request(settingsPath(base, identity), chatSettingsCleared, { method: 'DELETE' });
}
